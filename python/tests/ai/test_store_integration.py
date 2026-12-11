"""Persistence, review workflow and CLI against an isolated temporary PostgreSQL database."""

from __future__ import annotations

import argparse
import dataclasses
from datetime import UTC, date, datetime
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from quantlab.ai import cli as ai_cli
from quantlab.ai.prompts import PromptImmutabilityError, PromptRegistry
from quantlab.ai.providers import FakeProvider
from quantlab.ai.store import (
    ReviewPermissionError,
    ReviewTransitionError,
    get_output,
    list_outputs,
    register_prompt_version,
    review_output,
)
from quantlab.ai.workflows import AIRunner, WorkflowResult, news_analyst
from quantlab.common import contract_store
from quantlab.common.db import transaction
from quantlab.contracts.generated.common_schema import Actor
from quantlab.contracts.generated.event_impact_assessment_schema import EventImpactAssessment
from tests.ai.synthetic import synthetic_brief_inputs, synthetic_news_event
from tests.ai.test_workflows import NEWS_OK

pytestmark = pytest.mark.integration

HUMAN = Actor(type="human", id="alice")
NOW = datetime(2031, 3, 5, 9, 0, tzinfo=UTC)


def persist_news(db: psycopg.Connection[Any], response: dict[str, Any] = NEWS_OK) -> WorkflowResult:
    runner = AIRunner(provider=FakeProvider([response]), conn=db)
    return news_analyst(runner, [synthetic_news_event()])


def audit_actions(db: psycopg.Connection[Any], output_id: str) -> list[tuple[str, str]]:
    rows = db.execute(
        "SELECT actor_type, action FROM audit_logs WHERE subject_id=%s ORDER BY audit_id",
        (output_id,),
    ).fetchall()
    return [(r["actor_type"], r["action"]) for r in rows]


def test_output_and_drafts_persisted(db: psycopg.Connection[Any]) -> None:
    result = persist_news(db)
    oid = result.record.output_id
    stored = get_output(db, oid)
    assert stored == result.record and stored.status == "draft"
    [draft] = result.drafts
    assert isinstance(draft, EventImpactAssessment)
    got = contract_store.get(db, EventImpactAssessment, draft.assessment_id)
    assert got is not None and got.review_status == "draft" and got.ai_output_id == oid
    assert audit_actions(db, oid) == [("ai", "ai_output.created")]
    prompt = db.execute(
        "SELECT content_sha256 FROM ai_prompt_versions WHERE prompt_id='news_analyst'"
    ).fetchone()
    assert prompt is not None
    assert prompt["content_sha256"] == result.record.output["prompt"]["content_sha256"]
    view = db.execute(
        "SELECT ai_output_status FROM ai_draft_contracts WHERE ai_output_id=%s", (oid,)
    ).fetchone()
    assert view is not None and view["ai_output_status"] == "draft"
    assert oid in {r.output_id for r in list_outputs(db, status="draft", task_type="event_impact")}


def test_human_review_transitions_and_audit(db: psycopg.Connection[Any]) -> None:
    oid = persist_news(db).record.output_id
    reviewed = review_output(db, oid, actor=HUMAN, status="reviewed", notes="ok", now=NOW)
    assert reviewed.status == "reviewed" and reviewed.reviewed_by == "alice"
    accepted = review_output(db, oid, actor=HUMAN, status="accepted", now=NOW)
    assert get_output(db, oid) == accepted
    with pytest.raises(ReviewTransitionError):
        review_output(db, oid, actor=HUMAN, status="rejected", now=NOW)
    with pytest.raises(ReviewTransitionError):
        review_output(db, oid, actor=HUMAN, status="draft", now=NOW)
    history = db.execute(
        "SELECT from_status, to_status, reviewer FROM ai_output_reviews WHERE output_id=%s "
        "ORDER BY review_id",
        (oid,),
    ).fetchall()
    assert [(h["from_status"], h["to_status"]) for h in history] == [
        ("draft", "reviewed"),
        ("reviewed", "accepted"),
    ]
    assert audit_actions(db, oid)[-2:] == [
        ("human", "ai_output.reviewed"),
        ("human", "ai_output.reviewed"),
    ]
    view = db.execute(
        "SELECT ai_output_status FROM ai_draft_contracts WHERE ai_output_id=%s", (oid,)
    ).fetchone()
    assert view is not None and view["ai_output_status"] == "accepted"


@pytest.mark.parametrize(
    "actor",
    [
        Actor(type="ai", id="claude"),
        Actor(type="system", id="scheduler"),
        Actor(type="human", id="fake"),
    ],
)
def test_non_human_reviewers_denied(db: psycopg.Connection[Any], actor: Actor) -> None:
    # 'fake' is the provider name of the output: a model cannot review itself.
    oid = persist_news(db).record.output_id
    with pytest.raises(ReviewPermissionError):
        review_output(db, oid, actor=actor, status="accepted", now=NOW)
    stored = get_output(db, oid)
    assert stored is not None and stored.status == "draft"
    assert (actor.type, "ai_output.review_denied") in audit_actions(db, oid)


def test_guardrail_rejected_output_retained_without_drafts(db: psycopg.Connection[Any]) -> None:
    bad = {"assessments": [{**NEWS_OK["assessments"][0], "review_status": "accepted"}]}
    result = persist_news(db, bad)
    oid = result.record.output_id
    stored = get_output(db, oid)
    assert stored is not None and stored.status == "rejected"
    n = db.execute(
        "SELECT count(*) AS n FROM contract_records WHERE payload->>'ai_output_id'=%s", (oid,)
    ).fetchone()
    assert n is not None and n["n"] == 0
    with pytest.raises(ReviewTransitionError):
        review_output(db, oid, actor=HUMAN, status="accepted", now=NOW)


def test_database_guard_blocks_direct_escalation(db: psycopg.Connection[Any]) -> None:
    result = persist_news(db)
    oid = result.record.output_id
    with pytest.raises(psycopg.errors.RaiseException), db.transaction():
        db.execute("UPDATE ai_outputs SET status='accepted' WHERE output_id=%s", (oid,))
    with pytest.raises(psycopg.errors.RaiseException), db.transaction():
        db.execute(
            "UPDATE ai_outputs SET payload = jsonb_set(payload, '{status}', '\"accepted\"'), "
            "status='accepted', reviewed_by='x', reviewed_at=now(), model='other' "
            "WHERE output_id=%s",
            (oid,),
        )
    with pytest.raises(psycopg.errors.RaiseException), db.transaction():
        db.execute(
            "UPDATE ai_outputs SET payload = jsonb_set(payload, '{output}', '{}') "
            "WHERE output_id=%s",
            (oid,),
        )
    with pytest.raises(psycopg.errors.RaiseException), db.transaction():
        db.execute("DELETE FROM ai_outputs WHERE output_id=%s", (oid,))
    payload = result.record.model_dump(mode="json")
    payload.update(output_id="aio_direct", status="accepted")
    with pytest.raises(psycopg.errors.RaiseException), db.transaction():
        db.execute(
            """INSERT INTO ai_outputs (output_id, provider, model, task_type, prompt_id,
                   prompt_version, status, payload, created_at)
               VALUES ('aio_direct', 'x', 'y', 'other', 'p', 1, 'accepted', %s, now())""",
            (Jsonb(payload),),
        )


def test_prompt_version_content_is_immutable_in_db(db: psycopg.Connection[Any]) -> None:
    template = PromptRegistry().get("risk_analyst")
    register_prompt_version(db, template)
    register_prompt_version(db, template)  # idempotent
    altered = dataclasses.replace(template, content_sha256="0" * 64)
    with pytest.raises(PromptImmutabilityError):
        register_prompt_version(db, altered)
    with pytest.raises(psycopg.errors.RaiseException), db.transaction():
        db.execute("DELETE FROM ai_prompt_versions WHERE prompt_id='risk_analyst'")


# --------------------------------------------------------------------------- CLI

CLI_DAY = date(2031, 5, 6)


def run_cli(argv: list[str]) -> int:
    # Only the AI sub-commands: independent of other engines' CLI modules.
    parser = argparse.ArgumentParser(prog="quantlab")
    ai_cli.register(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args(argv)
    code: int = args.func(args)
    return code


def test_cli_brief_list_review(
    database_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("QUANTLAB_DATABASE_URL", database_url)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    inputs = synthetic_brief_inputs(CLI_DAY)
    with transaction(database_url) as conn:
        for m in (*inputs.snapshots, *inputs.regimes, *inputs.news, *inputs.quality_reports):
            contract_store.publish(conn, m)

    assert run_cli(["ai", "brief", "--date", CLI_DAY.isoformat(), "--provider", "anthropic"]) == 2
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().err

    assert run_cli(["ai", "brief", "--date", CLI_DAY.isoformat(), "--provider", "fake"]) == 0
    captured = capsys.readouterr()
    assert "43000.12" in captured.out and "dq_synth_1" in captured.out
    oid = captured.err.split("AI output ")[1].split(":")[0]

    assert run_cli(["ai", "list", "--status", "draft"]) == 0
    listing = capsys.readouterr().out
    assert oid in listing and "market_report@1" in listing and "guardrails=pass" in listing

    assert (
        run_cli(["ai", "review", "--output-id", oid, "--status", "accepted", "--reviewer", "alice"])
        == 0
    )
    assert "status=accepted" in capsys.readouterr().out
    assert (
        run_cli(["ai", "review", "--output-id", oid, "--status", "rejected", "--reviewer", "alice"])
        == 1
    )
    assert (
        run_cli(
            [
                "ai",
                "review",
                "--output-id",
                "aio_missing",
                "--status",
                "accepted",
                "--reviewer",
                "a",
            ]
        )
        == 1
    )

    assert (
        run_cli(
            ["ai", "brief", "--date", CLI_DAY.isoformat(), "--provider", "fake", "--no-persist"]
        )
        == 0
    )
    with transaction(database_url) as conn:
        n = conn.execute(
            "SELECT count(*) AS n FROM ai_outputs WHERE task_type='market_report' "
            "AND payload->'output'->'artifacts'->>'report.md' LIKE %s",
            (f"%{CLI_DAY.isoformat()}%",),
        ).fetchone()
    assert n is not None and n["n"] == 1

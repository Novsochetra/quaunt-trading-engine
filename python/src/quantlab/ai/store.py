"""Persistence and human review of AI outputs.

* ``ai_outputs`` (foundation table) holds each :class:`AIOutputRecord`; its current review state
  lives there. Migration 0800 adds a trigger that keeps the record's provenance immutable,
  allows only ``draft``/``rejected`` on insert and only forward review transitions on update,
  and forbids deletes.
* Draft contracts produced by a workflow (``EventImpactAssessment``, ``ResearchQuestion``,
  ``Hypothesis``, ``ResearchCritique``) are published to the append-only contract store with
  ``review_status='draft'`` and ``ai_output_id`` set; their current review state is the linked
  AIOutputRecord status (view ``ai_draft_contracts``).
* Reviews: only a **human** actor may move ``draft -> reviewed|accepted|rejected`` or
  ``reviewed -> accepted|rejected``. Every review (and every denied attempt) is audit-logged and
  appended to ``ai_output_reviews``.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from quantlab.ai.prompts import PromptImmutabilityError, PromptTemplate
from quantlab.common import contract_store
from quantlab.common.timeutils import ensure_utc, system_clock
from quantlab.contracts import from_payload, to_payload
from quantlab.contracts.generated.ai_output_record_schema import AIOutputRecord
from quantlab.contracts.generated.common_schema import Actor

REVIEW_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"reviewed", "accepted", "rejected"}),
    "reviewed": frozenset({"accepted", "rejected"}),
}


class OutputNotFoundError(LookupError):
    pass


class ReviewPermissionError(PermissionError):
    """Only human actors may change the review status of an AI output."""


class ReviewTransitionError(ValueError):
    pass


def register_prompt_version(conn: psycopg.Connection[Any], template: PromptTemplate) -> None:
    """Record the exact prompt content used; a different hash for the same version is refused."""
    conn.execute(
        """INSERT INTO ai_prompt_versions (prompt_id, prompt_version, task_type, content_sha256,
                                           content)
           VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (prompt_id, prompt_version) DO NOTHING""",
        (
            template.prompt_id,
            template.version,
            template.task_type,
            template.content_sha256,
            template.content,
        ),
    )
    row = conn.execute(
        "SELECT content_sha256 FROM ai_prompt_versions WHERE prompt_id=%s AND prompt_version=%s",
        (template.prompt_id, template.version),
    ).fetchone()
    if row is None or row["content_sha256"] != template.content_sha256:
        raise PromptImmutabilityError(
            f"prompt {template.key} was previously used with different content"
        )


def save_output(
    conn: psycopg.Connection[Any],
    record: AIOutputRecord,
    drafts: Sequence[BaseModel],
    template: PromptTemplate,
) -> None:
    payload = to_payload(record)
    if payload["status"] not in {"draft", "rejected"}:
        raise ReviewTransitionError("new AI outputs must start as draft (or guardrail-rejected)")
    register_prompt_version(conn, template)
    conn.execute(
        """INSERT INTO ai_outputs (output_id, provider, model, task_type, prompt_id,
                                   prompt_version, status, payload, created_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (
            record.output_id,
            record.provider,
            record.model,
            record.task_type,
            record.prompt_id,
            record.prompt_version,
            record.status,
            Jsonb(payload),
            record.created_at,
        ),
    )
    keys = [contract_store.publish(conn, d) for d in drafts]
    contract_store.audit(
        conn,
        actor_type="ai",
        actor_id=f"{record.provider}:{record.model}",
        action="ai_output.created",
        subject_type="AIOutputRecord",
        subject_id=record.output_id,
        details={
            "status": record.status,
            "task_type": record.task_type,
            "prompt": f"{record.prompt_id}@{record.prompt_version}",
            "drafts": [f"{type(d).__name__}:{k}" for d, k in zip(drafts, keys, strict=True)],
        },
    )


def get_output(conn: psycopg.Connection[Any], output_id: str) -> AIOutputRecord | None:
    row = conn.execute("SELECT payload FROM ai_outputs WHERE output_id=%s", (output_id,)).fetchone()
    return None if row is None else from_payload(AIOutputRecord, row["payload"])


def list_outputs(
    conn: psycopg.Connection[Any],
    *,
    status: str | None = None,
    task_type: str | None = None,
    limit: int = 50,
) -> list[AIOutputRecord]:
    rows = conn.execute(
        """SELECT payload FROM ai_outputs
           WHERE (%(status)s::text IS NULL OR status = %(status)s)
             AND (%(task)s::text IS NULL OR task_type = %(task)s)
           ORDER BY created_at DESC, output_id DESC LIMIT %(limit)s""",
        {"status": status, "task": task_type, "limit": limit},
    ).fetchall()
    return [from_payload(AIOutputRecord, r["payload"]) for r in rows]


def review_output(
    conn: psycopg.Connection[Any],
    output_id: str,
    *,
    actor: Actor,
    status: str,
    notes: str | None = None,
    now: datetime | None = None,
) -> AIOutputRecord:
    """Change the review status of an AI output. Human actors only; audit-logged."""
    row = conn.execute(
        "SELECT payload FROM ai_outputs WHERE output_id=%s FOR UPDATE", (output_id,)
    ).fetchone()
    if row is None:
        raise OutputNotFoundError(output_id)
    record = from_payload(AIOutputRecord, row["payload"])
    if actor.type != "human" or actor.id.strip().lower() in {
        record.provider.lower(),
        record.model.lower(),
    }:
        contract_store.audit(
            conn,
            actor_type=actor.type,
            actor_id=actor.id,
            action="ai_output.review_denied",
            subject_type="AIOutputRecord",
            subject_id=output_id,
            details={"requested_status": status, "reason": "only human reviewers may review"},
        )
        raise ReviewPermissionError(
            f"{actor.type} actor '{actor.id}' may not change AI output status; human review only"
        )
    allowed = REVIEW_TRANSITIONS.get(record.status, frozenset())
    if status not in allowed:
        raise ReviewTransitionError(
            f"cannot move AI output {output_id} from '{record.status}' to '{status}'"
        )
    reviewed_at = ensure_utc(now or system_clock())
    payload = to_payload(record)
    payload.update(
        status=status,
        reviewed_by=actor.id,
        reviewed_at=reviewed_at.isoformat().replace("+00:00", "Z"),
        review_notes=notes,
    )
    updated = from_payload(AIOutputRecord, payload)
    conn.execute(
        """UPDATE ai_outputs SET status=%s, payload=%s, reviewed_by=%s, reviewed_at=%s
           WHERE output_id=%s""",
        (status, Jsonb(to_payload(updated)), actor.id, reviewed_at, output_id),
    )
    conn.execute(
        """INSERT INTO ai_output_reviews (output_id, from_status, to_status, reviewer,
                                          reviewer_type, notes, reviewed_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        (output_id, record.status, status, actor.id, actor.type, notes, reviewed_at),
    )
    contract_store.audit(
        conn,
        actor_type="human",
        actor_id=actor.id,
        action="ai_output.reviewed",
        subject_type="AIOutputRecord",
        subject_id=output_id,
        details={"from": record.status, "to": status, "notes": notes},
    )
    return updated

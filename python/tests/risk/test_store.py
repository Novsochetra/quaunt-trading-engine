"""Policy store, assessment persistence, guarded evaluation and circuit breaker (temp DB)."""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest

from quantlab.common.contract_store import ImmutableRecordError
from quantlab.common.contract_store import get as get_contract
from quantlab.common.db import connect
from quantlab.contracts.generated.common_schema import Actor
from quantlab.contracts.generated.risk_assessment_schema import RiskAssessment
from quantlab.risk import (
    ActorNotAllowedError,
    EquityPoint,
    assess_and_record,
    create_policy,
    disengage,
    engage,
    engage_file,
    get_assessment,
    get_policy,
    kill_switch_status,
    policy_versions,
    record_assessment,
    run_circuit_breaker,
)
from tests.risk.factories import (
    HUMAN,
    NOW,
    limits_doc,
    make_context,
    make_permission,
    make_policy,
    make_request,
    run,
    settings,
)

pytestmark = pytest.mark.integration


def test_policy_versions_are_immutable(db: psycopg.Connection[Any]) -> None:
    v1 = create_policy(db, "store_a", limits_doc(), HUMAN, now=NOW)
    assert v1.version == 1
    assert create_policy(db, "store_a", limits_doc(), HUMAN, now=NOW).version == 1  # idempotent
    v2 = create_policy(db, "store_a", limits_doc(max_leverage="1.5"), HUMAN, now=NOW)
    assert v2.version == 2
    again_v1 = get_policy(db, "store_a", 1)
    assert again_v1 == v1 and again_v1.limits.max_leverage == Decimal("2")
    latest = get_policy(db, "store_a")
    assert latest is not None and latest.version == 2
    assert [p.version for p in policy_versions(db, "store_a")] == [1, 2]
    with pytest.raises(psycopg.errors.RaiseException):
        db.execute("UPDATE risk_policies SET limits = '{}'::jsonb WHERE policy_id='store_a'")


def test_policy_changes_are_audited(db: psycopg.Connection[Any]) -> None:
    create_policy(db, "store_b", limits_doc(), HUMAN, now=NOW)
    create_policy(db, "store_b", limits_doc(max_open_positions=2), HUMAN, now=NOW)
    rows = db.execute(
        "SELECT subject_id, actor_type, actor_id, details FROM audit_logs "
        "WHERE subject_type='risk_policy' AND subject_id LIKE 'store_b@%' ORDER BY audit_id"
    ).fetchall()
    assert [r["subject_id"] for r in rows] == ["store_b@1", "store_b@2"]
    assert rows[1]["details"]["previous_version"] == 1
    assert all(r["actor_type"] == "human" and r["actor_id"] == "alice" for r in rows)


@pytest.mark.parametrize("actor_type", ["ai", "system"])
def test_only_humans_create_policies(db: psycopg.Connection[Any], actor_type: str) -> None:
    actor = Actor.model_validate({"type": actor_type, "id": "x"})
    with pytest.raises(ActorNotAllowedError):
        create_policy(db, "store_c", limits_doc(), actor)
    assert get_policy(db, "store_c") is None


def test_db_rejects_non_human_policy_rows(db: psycopg.Connection[Any]) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute(
            "INSERT INTO risk_policies VALUES ('sneaky', 1, '{}'::jsonb, %s, 'ai', 'claude', now())",
            ("0" * 64,),
        )


def test_corrupted_policy_row_detected(db: psycopg.Connection[Any]) -> None:
    db.execute(
        "INSERT INTO risk_policies VALUES ('corrupt', 1, %s::jsonb, %s, 'human', 'x', now())",
        (json.dumps(limits_doc()), "0" * 64),
    )
    with pytest.raises(ImmutableRecordError, match="corrupted"):
        get_policy(db, "corrupt")


def test_record_assessment_idempotent_and_published(db: psycopg.Connection[Any]) -> None:
    policy = create_policy(db, "core", limits_doc(), HUMAN, now=NOW - timedelta(days=1))
    a = run(policy=policy)
    assert record_assessment(db, a) == a.assessment_id
    assert record_assessment(db, a) == a.assessment_id
    assert get_assessment(db, a.assessment_id) == a
    assert get_contract(db, RiskAssessment, a.assessment_id) == a
    row = db.execute(
        "SELECT decision, failed_checks FROM risk_assessments WHERE assessment_id=%s",
        (a.assessment_id,),
    ).fetchone()
    assert row is not None and row["decision"] == "approve" and row["failed_checks"] == []
    with pytest.raises(psycopg.errors.RaiseException):
        db.execute("DELETE FROM risk_assessments")


def test_assessment_requires_stored_policy(db: psycopg.Connection[Any]) -> None:
    a = run(
        policy=make_policy(policy_id="never_stored"),
        context=make_context(permission=make_permission(risk_policy_id="never_stored")),
    )
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        record_assessment(db, a)


def test_assess_and_record_uses_persisted_kill_switch(
    db: psycopg.Connection[Any], tmp_path: Path
) -> None:
    policy = create_policy(db, "core", limits_doc(), HUMAN, now=NOW - timedelta(days=1))
    disengage(db, HUMAN, "baseline")
    ok = assess_and_record(
        db, make_request(), make_context(), policy, data_dir=tmp_path, settings=settings()
    )
    assert ok.decision == "approve"

    engage(db, Actor(type="system", id="ops"), "synthetic emergency")
    # the caller's context claims "not engaged" - the persisted state wins
    blocked = assess_and_record(
        db,
        make_request(request_id="req_2", idempotency_key="cid_2"),
        make_context(kill_switch_engaged=False),
        policy,
        data_dir=tmp_path,
        settings=settings(),
    )
    assert blocked.decision == "reject"
    assert [c.check for c in blocked.checks if not c.passed] == ["kill_switch"]
    stored = db.execute(
        "SELECT failed_checks FROM risk_assessments WHERE assessment_id=%s",
        (blocked.assessment_id,),
    ).fetchone()
    assert stored is not None and stored["failed_checks"] == ["kill_switch"]


def test_assess_and_record_file_override(db: psycopg.Connection[Any], tmp_path: Path) -> None:
    policy = create_policy(db, "core", limits_doc(), HUMAN, now=NOW - timedelta(days=1))
    disengage(db, HUMAN, "baseline")
    engage_file(tmp_path, HUMAN, "operator override")
    a = assess_and_record(
        db, make_request(), make_context(), policy, data_dir=tmp_path, settings=settings()
    )
    assert a.decision == "reject"


def test_assess_and_record_db_failure_never_approves(database_url: str, tmp_path: Path) -> None:
    conn = connect(database_url)
    policy = get_policy(conn, "core") or make_policy()
    conn.close()
    with pytest.raises(psycopg.Error):
        assess_and_record(
            conn, make_request(), make_context(), policy, data_dir=tmp_path, settings=settings()
        )


def test_circuit_breaker_engages_kill_switch(database_url: str, tmp_path: Path) -> None:
    policy = make_policy()
    pts = [
        EquityPoint(NOW - timedelta(days=2), Decimal("10000")),
        EquityPoint(NOW, Decimal("7000")),
    ]
    try:
        d = run_circuit_breaker(database_url, tmp_path, pts, NOW, policy)
        assert d.trip
        st = kill_switch_status(database_url, tmp_path)
        assert st.engaged and st.actor == "system:engine06.risk.circuit_breaker"
        # second run does not add another transition
        with connect(database_url) as conn:
            before = conn.execute("SELECT count(*) AS n FROM risk_kill_switch").fetchone()
        run_circuit_breaker(database_url, tmp_path, pts, NOW, policy)
        with connect(database_url) as conn:
            after = conn.execute("SELECT count(*) AS n FROM risk_kill_switch").fetchone()
        assert before == after
    finally:
        with connect(database_url) as conn, conn.transaction():
            disengage(conn, HUMAN, "breaker drill over")


def test_circuit_breaker_no_trip_no_change(database_url: str, tmp_path: Path) -> None:
    pts = [
        EquityPoint(NOW - timedelta(days=2), Decimal("10000")),
        EquityPoint(NOW, Decimal("9990")),
    ]
    assert not run_circuit_breaker(database_url, tmp_path, pts, NOW, make_policy()).trip
    assert not (tmp_path / "KILL_SWITCH").exists()


def test_circuit_breaker_db_down_uses_file(tmp_path: Path) -> None:
    pts = [
        EquityPoint(NOW - timedelta(days=2), Decimal("10000")),
        EquityPoint(NOW, Decimal("7000")),
    ]
    unreachable = "postgresql://nobody:nothing@127.0.0.1:1/none"
    assert run_circuit_breaker(unreachable, tmp_path, pts, NOW, make_policy()).trip
    assert (tmp_path / "KILL_SWITCH").exists()

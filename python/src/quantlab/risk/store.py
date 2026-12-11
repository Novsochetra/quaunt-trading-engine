"""Persistence for risk policies and assessments, plus the DB-backed guard entry points.

* ``create_policy``: humans only; identical limits => existing latest version (idempotent);
  different limits => new version. Rows are immutable (DB trigger). Audit-logged.
* ``record_assessment``: ``risk_assessments`` row + ``contract_records`` + audit log.
* ``assess_and_record``: what Engine 07 calls before submitting an order - merges the persisted
  kill switch state (file + DB, fail closed) into the context, evaluates, persists.
* ``run_circuit_breaker``: engages the kill switch when hard limits are breached.

Transactions are the caller's responsibility (functions do not commit), except
``run_circuit_breaker`` whose engagement is committed independently via ``engage_failsafe``.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from quantlab.common.config import Settings
from quantlab.common.contract_store import ImmutableRecordError, audit, publish
from quantlab.common.hashing import sha256_json
from quantlab.common.log import get_logger, log_event
from quantlab.common.timeutils import ensure_utc, system_clock
from quantlab.contracts import to_payload
from quantlab.contracts.generated.common_schema import Actor
from quantlab.contracts.generated.execution_request_schema import ExecutionRequest
from quantlab.contracts.generated.risk_assessment_schema import RiskAssessment
from quantlab.risk.context import RiskContext
from quantlab.risk.guard import PRODUCER, evaluate, failed_checks
from quantlab.risk.killswitch import engage_failsafe, kill_switch_status, read_kill_switch
from quantlab.risk.monitors import BreakerDecision, EquityPoint, circuit_breaker
from quantlab.risk.policy import RiskLimits, RiskPolicy

_log = get_logger(__name__)
CIRCUIT_BREAKER_ACTOR = Actor(type="system", id="engine06.risk.circuit_breaker")


class ActorNotAllowedError(PermissionError):
    """The actor type may not perform this action (e.g. AI creating a policy)."""


def _row_to_policy(row: Mapping[str, Any]) -> RiskPolicy:
    policy = RiskPolicy(
        policy_id=str(row["policy_id"]),
        version=int(row["version"]),
        limits=RiskLimits.from_json(row["limits"]),
        created_by=Actor(type=row["created_by_type"], id=row["created_by_id"]),
        created_at=row["created_at"],
    )
    if policy.limits_hash != row["limits_hash"]:
        raise ImmutableRecordError(f"risk policy {policy.policy_id}@{policy.version} corrupted")
    return policy


_POLICY_COLS = "policy_id, version, limits, limits_hash, created_by_type, created_by_id, created_at"


def get_policy(
    conn: psycopg.Connection[Any], policy_id: str, version: int | None = None
) -> RiskPolicy | None:
    """A specific version, or the latest one when ``version`` is None."""
    if version is None:
        row = conn.execute(
            f"SELECT {_POLICY_COLS} FROM risk_policies WHERE policy_id=%s "
            "ORDER BY version DESC LIMIT 1",
            (policy_id,),
        ).fetchone()
    else:
        row = conn.execute(
            f"SELECT {_POLICY_COLS} FROM risk_policies WHERE policy_id=%s AND version=%s",
            (policy_id, version),
        ).fetchone()
    return None if row is None else _row_to_policy(row)


def policy_versions(conn: psycopg.Connection[Any], policy_id: str) -> list[RiskPolicy]:
    rows = conn.execute(
        f"SELECT {_POLICY_COLS} FROM risk_policies WHERE policy_id=%s ORDER BY version",
        (policy_id,),
    ).fetchall()
    return [_row_to_policy(r) for r in rows]


def create_policy(
    conn: psycopg.Connection[Any],
    policy_id: str,
    limits: Mapping[str, Any] | RiskLimits,
    actor: Actor,
    *,
    now: datetime | None = None,
) -> RiskPolicy:
    """Create a new policy version (humans only). Identical limits return the latest version."""
    if actor.type != "human":
        raise ActorNotAllowedError(f"only a human may create risk policies (got {actor.type})")
    parsed = limits if isinstance(limits, RiskLimits) else RiskLimits.from_json(limits)
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"risk_policy:{policy_id}",))
    latest = get_policy(conn, policy_id)
    if latest is not None and latest.limits_hash == parsed.content_hash:
        return latest
    policy = RiskPolicy(
        policy_id=policy_id,
        version=1 if latest is None else latest.version + 1,
        limits=parsed,
        created_by=actor,
        created_at=ensure_utc(now) if now is not None else system_clock(),
    )
    conn.execute(
        f"INSERT INTO risk_policies ({_POLICY_COLS}) VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (
            policy.policy_id,
            policy.version,
            Jsonb(policy.limits.to_json()),
            policy.limits_hash,
            actor.type,
            actor.id,
            policy.created_at,
        ),
    )
    audit(
        conn,
        actor_type=actor.type,
        actor_id=actor.id,
        action="risk_policy.create_version",
        subject_type="risk_policy",
        subject_id=f"{policy.policy_id}@{policy.version}",
        details={
            "previous_version": None if latest is None else latest.version,
            "limits_hash": policy.limits_hash,
            "limits": policy.limits.to_json(),
        },
    )
    return policy


def record_assessment(conn: psycopg.Connection[Any], assessment: RiskAssessment) -> str:
    """Persist an assessment (idempotent for identical content; immutable otherwise)."""
    payload = to_payload(assessment)
    digest = sha256_json(payload)
    failed = failed_checks(assessment)
    row = conn.execute(
        """INSERT INTO risk_assessments (assessment_id, subject_type, subject_id, policy_id,
               policy_version, decision, failed_checks, evaluated_at, payload, payload_hash)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (assessment_id) DO NOTHING RETURNING assessment_id""",
        (
            assessment.assessment_id,
            assessment.subject_type,
            assessment.subject_id,
            assessment.policy_id,
            assessment.policy_version,
            assessment.decision,
            failed,
            assessment.evaluated_at,
            Jsonb(payload),
            digest,
        ),
    ).fetchone()
    if row is None:
        existing = conn.execute(
            "SELECT payload_hash FROM risk_assessments WHERE assessment_id=%s",
            (assessment.assessment_id,),
        ).fetchone()
        if existing is None or existing["payload_hash"] != digest:
            raise ImmutableRecordError(f"risk assessment {assessment.assessment_id} differs")
        return assessment.assessment_id
    publish(conn, assessment)
    audit(
        conn,
        actor_type="system",
        actor_id=PRODUCER,
        action=f"risk_assessment.{assessment.decision}",
        subject_type=assessment.subject_type,
        subject_id=assessment.subject_id,
        details={
            "assessment_id": assessment.assessment_id,
            "policy": f"{assessment.policy_id}@{assessment.policy_version}",
            "failed_checks": failed,
        },
    )
    return assessment.assessment_id


def get_assessment(conn: psycopg.Connection[Any], assessment_id: str) -> RiskAssessment | None:
    row = conn.execute(
        "SELECT payload FROM risk_assessments WHERE assessment_id=%s", (assessment_id,)
    ).fetchone()
    return None if row is None else RiskAssessment.model_validate(row["payload"])


def assess_and_record(
    conn: psycopg.Connection[Any],
    request: ExecutionRequest,
    context: RiskContext,
    policy: RiskPolicy,
    *,
    data_dir: Path,
    settings: Settings | None = None,
) -> RiskAssessment:
    """Pre-trade gate for Engine 07: persisted kill switch state (fail closed) OR the context's
    own flag, then :func:`evaluate`, then persist. Only ``decision == 'approve'`` permits an
    order. Raises if persistence fails (=> caller must not submit)."""
    ks = read_kill_switch(conn, data_dir)
    engaged = ks.engaged or context.kill_switch_engaged is True
    ctx = dataclasses.replace(context, kill_switch_engaged=engaged)
    assessment = evaluate(request, ctx, policy, settings=settings)
    record_assessment(conn, assessment)
    log_event(
        _log,
        "risk assessment",
        request_id=request.request_id,
        decision=assessment.decision,
        failed_checks=failed_checks(assessment),
        kill_switch_source=ks.source,
    )
    return assessment


def run_circuit_breaker(
    database_url: str | None,
    data_dir: Path,
    points: Sequence[EquityPoint],
    now: datetime,
    policy: RiskPolicy,
) -> BreakerDecision:
    """Check hard limits on the equity series; engage the kill switch (DB, or file if the DB is
    unavailable) when breached. Engagement is committed independently of any caller."""
    decision = circuit_breaker(points, now, policy.limits)
    if decision.trip:
        if kill_switch_status(database_url, data_dir).db_engaged is True:
            return decision  # already engaged and recorded; avoid duplicate transitions
        reason = "circuit breaker: " + "; ".join(decision.reasons)
        where = engage_failsafe(database_url, data_dir, CIRCUIT_BREAKER_ACTOR, reason, now)
        log_event(_log, "circuit breaker tripped", reasons=list(decision.reasons), recorded=where)
    return decision

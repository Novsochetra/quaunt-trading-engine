"""Strategy Approval Manager: promotion lifecycle, approvals and trading permissions.

State = the ``stage_to`` of the latest ``strategy_approvals`` row of one exact strategy version
(``research_candidate`` when there is none). Transitions (each one a ``StrategyApproval``
contract + DB row + audit entry; DB trigger and CHECKs enforce the same rules):

==========================  ==============================  ===============================
decision                    to                              who / evidence
==========================  ==============================  ===============================
approved (advance)          next stage only (no skipping)   exploratory_backtest ..
                                                            paper_trading: system or human +
                                                            passing ValidationReport for
                                                            exactly that stage and version
approved                    human_approval                  human + passing paper evidence
approved                    controlled_live_eligible        human + passing paper evidence
paused                      paused                          anyone incl. AI (safer only)
approved (resume)           the stage paused from           human
rejected                    rejected / retired (terminal)   human or system
returned_for_research       research_candidate              human or system
==========================  ==============================  ===============================

An AI actor can never approve (schema ``if/then``, code, DB CHECK); it may only pause.

Permissions: approval to ``paper_trading`` issues a **paper** ``TradingPermission``; approval to
``controlled_live_eligible`` issues a **live** one (both name a human-created risk policy
id/version that allows the mode and the instrument - so they pass
``quantlab.risk.check_permission``). Pause, reject, retire and return revoke every active
permission of the version (append-only revocation rows); resume to ``paper_trading`` /
``controlled_live_eligible`` issues a fresh permission.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from quantlab.common import contract_store
from quantlab.common.hashing import new_id
from quantlab.common.log import get_logger, log_event
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import ensure_utc, system_clock, to_iso_z
from quantlab.contracts import from_payload, to_payload
from quantlab.contracts.generated.common_schema import Actor
from quantlab.contracts.generated.strategy_approval_schema import StrategyApproval
from quantlab.contracts.generated.trading_permission_schema import TradingPermission
from quantlab.risk import RiskPolicy, get_policy, instrument_key
from quantlab.strategy.registry import require_spec
from quantlab.validation.paper import (
    assess_paper_evidence,
    collect_paper_evidence,
    record_assessment,
)
from quantlab.validation.policy import (
    DEFAULT_POLICY,
    PROMOTION_ORDER,
    REPORT_STAGES,
    GatePolicy,
)
from quantlab.validation.store import get_report, get_run

log = get_logger(__name__)
PRODUCER = "engine06.validation.approvals"
PRODUCER_VERSION = "1.0.0"
SYSTEM = Actor(type="system", id="engine06.validation")
HUMAN_ONLY = frozenset({"human_approval", "controlled_live_eligible"})
TERMINAL = frozenset({"rejected", "retired"})
PAPER_VALIDITY = timedelta(days=90)
LIVE_VALIDITY = timedelta(days=30)


class LifecycleError(RuntimeError):
    """A requested transition is not allowed (wrong stage, actor, evidence or version)."""


@dataclass(frozen=True)
class StageState:
    strategy_id: str
    version: str
    stage: str
    seq: int
    paused_from: str | None


@dataclass(frozen=True)
class Transition:
    approval: StrategyApproval
    permission: TradingPermission | None = None
    revoked: tuple[str, ...] = ()


# --------------------------------------------------------------------------- state
def current_stage(conn: psycopg.Connection[Any], strategy_id: str, version: str) -> StageState:
    row = conn.execute(
        """SELECT stage_from, stage_to, seq FROM strategy_approvals
           WHERE strategy_id=%s AND version=%s ORDER BY seq DESC LIMIT 1""",
        (strategy_id, version),
    ).fetchone()
    if row is None:
        return StageState(strategy_id, version, "research_candidate", 0, None)
    stage = str(row["stage_to"])
    return StageState(
        strategy_id,
        version,
        stage,
        int(row["seq"]),
        str(row["stage_from"]) if stage == "paused" else None,
    )


def history(
    conn: psycopg.Connection[Any], strategy_id: str, version: str
) -> list[StrategyApproval]:
    rows = conn.execute(
        "SELECT payload FROM strategy_approvals WHERE strategy_id=%s AND version=%s ORDER BY seq",
        (strategy_id, version),
    ).fetchall()
    return [from_payload(StrategyApproval, r["payload"]) for r in rows]


def get_approval(conn: psycopg.Connection[Any], approval_id: str) -> StrategyApproval | None:
    row = conn.execute(
        "SELECT payload FROM strategy_approvals WHERE approval_id=%s", (approval_id,)
    ).fetchone()
    return None if row is None else from_payload(StrategyApproval, row["payload"])


def next_stage(stage: str) -> str | None:
    if stage not in PROMOTION_ORDER or stage == PROMOTION_ORDER[-1]:
        return None
    return PROMOTION_ORDER[PROMOTION_ORDER.index(stage) + 1]


# --------------------------------------------------------------------------- recording
def _record(  # noqa: PLR0917
    conn: psycopg.Connection[Any],
    state: StageState,
    stage_to: str,
    decision: str,
    actor: Actor,
    reason: str,
    *,
    report_id: str | None = None,
    paper_assessment_id: str | None = None,
    now: datetime,
) -> StrategyApproval:
    if not reason.strip():
        raise LifecycleError("a reason is required")
    payload = {
        "schema_version": "1.0.0",
        "approval_id": new_id("appr"),
        "strategy": {"strategy_id": state.strategy_id, "strategy_version": state.version},
        "stage_from": state.stage,
        "stage_to": stage_to,
        "decision": decision,
        "validation_report_id": report_id,
        "approver": {"type": actor.type, "id": actor.id},
        "reason": reason,
        "decided_at": to_iso_z(now),
        "provenance": provenance(
            PRODUCER,
            PRODUCER_VERSION,
            [
                {"kind": "contract", "ref": ref, "content_hash": None, "retrieved_at": None}
                for ref in (
                    f"ValidationReport:{report_id}" if report_id else None,
                    f"PaperTradingAssessment:{paper_assessment_id}"
                    if paper_assessment_id
                    else None,
                )
                if ref
            ],
            created_at=now,
        ),
    }
    approval = from_payload(StrategyApproval, payload)  # schema: AI never approves, live=human
    conn.execute(
        """INSERT INTO strategy_approvals (approval_id, strategy_id, version, seq, stage_from,
               stage_to, decision, validation_report_id, paper_assessment_id, approver_type,
               approver_id, reason, decided_at, payload)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            approval.approval_id,
            state.strategy_id,
            state.version,
            state.seq + 1,
            state.stage,
            stage_to,
            decision,
            report_id,
            paper_assessment_id,
            actor.type,
            actor.id,
            reason,
            now,
            Jsonb(to_payload(approval)),
        ),
    )
    contract_store.publish(conn, approval)
    contract_store.audit(
        conn,
        actor_type=actor.type,
        actor_id=actor.id,
        action=f"strategy_{decision}",
        subject_type="strategy_version",
        subject_id=f"{state.strategy_id}@{state.version}",
        details={
            "approval_id": approval.approval_id,
            "stage_from": state.stage,
            "stage_to": stage_to,
            "validation_report_id": report_id,
            "paper_assessment_id": paper_assessment_id,
            "reason": reason,
        },
    )
    log_event(
        log,
        "strategy_stage_changed",
        strategy=f"{state.strategy_id}@{state.version}",
        stage_from=state.stage,
        stage_to=stage_to,
        decision=decision,
        actor=f"{actor.type}:{actor.id}",
    )
    return approval


def _lock(conn: psycopg.Connection[Any], strategy_id: str, version: str) -> StageState:
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"strategy_stage:{strategy_id}@{version}",)
    )
    require_spec(conn, strategy_id, version)
    return current_stage(conn, strategy_id, version)


def _no_ai(actor: Actor, what: str) -> None:
    if actor.type == "ai":
        raise LifecycleError(f"an AI actor cannot {what} (AI may only pause)")


# --------------------------------------------------------------------------- transitions
def approve(  # noqa: PLR0917
    conn: psycopg.Connection[Any],
    strategy_id: str,
    version: str,
    to_stage: str,
    actor: Actor,
    reason: str,
    *,
    report_id: str | None = None,
    risk_policy: tuple[str, int | None] | None = None,
    gate_policy: GatePolicy = DEFAULT_POLICY,
    now: datetime | None = None,
) -> Transition:
    """Advance exactly one stage (see module table). Raises :class:`LifecycleError`."""
    now = ensure_utc(now) if now else system_clock()
    _no_ai(actor, "approve a strategy")
    state = _lock(conn, strategy_id, version)
    if state.stage in TERMINAL:
        raise LifecycleError(f"{strategy_id}@{version} is {state.stage} (terminal)")
    if state.stage == "paused":
        raise LifecycleError("strategy is paused: use resume")
    expected = next_stage(state.stage)
    if to_stage != expected:
        raise LifecycleError(
            f"{strategy_id}@{version} is at {state.stage}: the only permitted next stage is "
            f"{expected} (stages cannot be skipped), not {to_stage}"
        )
    if to_stage in HUMAN_ONLY and actor.type != "human":
        raise LifecycleError(f"{to_stage} requires a human approver")
    assessment_id = None
    if to_stage in REPORT_STAGES:
        if report_id is None:
            raise LifecycleError(f"{to_stage} requires a passing ValidationReport for that stage")
        run = get_run(conn, report_id)
        report = get_report(conn, report_id)
        if run is None or report is None:
            raise LifecycleError(f"validation report {report_id} not found")
        if (report.strategy.strategy_id, report.strategy.strategy_version) != (
            strategy_id,
            version,
        ):
            raise LifecycleError(
                f"report {report_id} validates {report.strategy.strategy_id}@"
                f"{report.strategy.strategy_version}, not {strategy_id}@{version}"
            )
        if str(report.target_stage) != to_stage:
            raise LifecycleError(
                f"report {report_id} is for stage {report.target_stage}, not {to_stage}"
            )
        if report.decision != "pass":
            raise LifecycleError(f"report {report_id} decision is {report.decision}: gates failed")
        if run["gate_policy_hash"] != gate_policy.content_hash:
            raise LifecycleError(
                f"report {report_id} used gate policy {run['gate_policy_id']}@"
                f"{run['gate_policy_version']}, not the approval policy "
                f"{gate_policy.policy_id}@{gate_policy.version}"
            )
    else:  # human_approval / controlled_live_eligible need paper evidence
        since = paper_since(conn, strategy_id, version)
        if to_stage == "human_approval":
            ev = collect_paper_evidence(conn, strategy_id, version, since)
            assessment = assess_paper_evidence(ev, gate_policy.paper)
            assessment_id = record_assessment(conn, assessment, gate_policy.paper, actor)
            if not assessment.passed:
                failed = [g.gate for g in assessment.gates if not g.passed]
                raise LifecycleError(f"paper-trading evidence insufficient: failed {failed}")
        else:
            assessment_id = _latest_passing_assessment(conn, strategy_id, version)
            if assessment_id is None:
                raise LifecycleError("no passing paper-trading assessment for this version")
    policy = None
    if to_stage in ("paper_trading", "controlled_live_eligible"):
        policy = _resolve_policy(conn, risk_policy)
        _check_policy(
            conn, strategy_id, version, policy, "paper" if to_stage == "paper_trading" else "live"
        )
    approval = _record(
        conn,
        state,
        to_stage,
        "approved",
        actor,
        reason,
        report_id=report_id,
        paper_assessment_id=assessment_id,
        now=now,
    )
    permission = None
    if policy is not None:
        mode = "paper" if to_stage == "paper_trading" else "live"
        permission = issue_permission(conn, approval, mode, policy, actor=actor, now=now)
    return Transition(approval, permission)


def apply_report(
    conn: psycopg.Connection[Any],
    report_id: str,
    *,
    actor: Actor = SYSTEM,
    risk_policy: tuple[str, int | None] | None = None,
    gate_policy: GatePolicy = DEFAULT_POLICY,
    now: datetime | None = None,
) -> Transition:
    """Act on a report: ``pass`` -> approve its stage (must be the next one); ``fail`` ->
    reject; ``needs_more_research`` -> return for research."""
    report = get_report(conn, report_id)
    if report is None:
        raise LifecycleError(f"validation report {report_id} not found")
    sid, ver = report.strategy.strategy_id, report.strategy.strategy_version
    stage = str(report.target_stage)
    if report.decision == "pass":
        return approve(
            conn,
            sid,
            ver,
            stage,
            actor,
            f"validation report {report_id} passed all {stage} gates",
            report_id=report_id,
            risk_policy=risk_policy,
            gate_policy=gate_policy,
            now=now,
        )
    failed = [g.gate for g in report.gates if not g.passed]
    if report.decision == "fail":
        return reject(
            conn,
            sid,
            ver,
            actor,
            f"validation report {report_id} failed {stage} gates: {failed}",
            report_id=report_id,
            now=now,
        )
    return return_for_research(
        conn,
        sid,
        ver,
        actor,
        f"validation report {report_id} needs more research: {failed}",
        report_id=report_id,
        now=now,
    )


def _close(  # noqa: PLR0917
    conn: psycopg.Connection[Any],
    strategy_id: str,
    version: str,
    stage_to: str,
    decision: str,
    actor: Actor,
    reason: str,
    *,
    report_id: str | None,
    now: datetime | None,
) -> Transition:
    now = ensure_utc(now) if now else system_clock()
    state = _lock(conn, strategy_id, version)
    if state.stage in TERMINAL:
        raise LifecycleError(f"{strategy_id}@{version} is already {state.stage}")
    approval = _record(conn, state, stage_to, decision, actor, reason, report_id=report_id, now=now)
    revoked = revoke_permissions(
        conn, strategy_id, version, f"{decision}: {reason}", actor, now=now
    )
    return Transition(approval, None, tuple(revoked))


def reject(
    conn: psycopg.Connection[Any],
    strategy_id: str,
    version: str,
    actor: Actor,
    reason: str,
    *,
    report_id: str | None = None,
    now: datetime | None = None,
) -> Transition:
    _no_ai(actor, "reject a strategy")
    return _close(
        conn,
        strategy_id,
        version,
        "rejected",
        "rejected",
        actor,
        reason,
        report_id=report_id,
        now=now,
    )


def retire(
    conn: psycopg.Connection[Any],
    strategy_id: str,
    version: str,
    actor: Actor,
    reason: str,
    *,
    now: datetime | None = None,
) -> Transition:
    _no_ai(actor, "retire a strategy")
    return _close(
        conn, strategy_id, version, "retired", "rejected", actor, reason, report_id=None, now=now
    )


def return_for_research(
    conn: psycopg.Connection[Any],
    strategy_id: str,
    version: str,
    actor: Actor,
    reason: str,
    *,
    report_id: str | None = None,
    now: datetime | None = None,
) -> Transition:
    _no_ai(actor, "return a strategy for research")
    return _close(
        conn,
        strategy_id,
        version,
        "research_candidate",
        "returned_for_research",
        actor,
        reason,
        report_id=report_id,
        now=now,
    )


def pause(
    conn: psycopg.Connection[Any],
    strategy_id: str,
    version: str,
    actor: Actor,
    reason: str,
    *,
    now: datetime | None = None,
) -> Transition:
    """Any actor (incl. AI) may pause: it only makes the system safer. Revokes permissions."""
    state = current_stage(conn, strategy_id, version)
    if state.stage in ("paused", "research_candidate", *TERMINAL):
        raise LifecycleError(f"cannot pause from {state.stage}")
    return _close(
        conn, strategy_id, version, "paused", "paused", actor, reason, report_id=None, now=now
    )


def resume(
    conn: psycopg.Connection[Any],
    strategy_id: str,
    version: str,
    actor: Actor,
    reason: str,
    *,
    risk_policy: tuple[str, int | None] | None = None,
    now: datetime | None = None,
) -> Transition:
    """Human only: back to the stage paused from (re-issuing a permission where applicable)."""
    now = ensure_utc(now) if now else system_clock()
    if actor.type != "human":
        raise LifecycleError("only a human can resume a paused strategy")
    state = _lock(conn, strategy_id, version)
    if state.stage != "paused" or state.paused_from is None:
        raise LifecycleError(f"{strategy_id}@{version} is not paused ({state.stage})")
    target = state.paused_from
    mode = {
        "paper_trading": "paper",
        "human_approval": "paper",
        "controlled_live_eligible": "live",
    }.get(target)
    policy = None
    if mode is not None:
        policy = _resolve_policy(conn, risk_policy)
        _check_policy(conn, strategy_id, version, policy, mode)
    approval = _record(conn, state, target, "approved", actor, reason, now=now)
    permission = None
    if policy is not None and mode is not None:
        permission = issue_permission(conn, approval, mode, policy, actor=actor, now=now)
    return Transition(approval, permission)


def paper_since(conn: psycopg.Connection[Any], strategy_id: str, version: str) -> datetime:
    row = conn.execute(
        """SELECT decided_at FROM strategy_approvals WHERE strategy_id=%s AND version=%s
           AND stage_to='paper_trading' AND decision='approved' ORDER BY seq DESC LIMIT 1""",
        (strategy_id, version),
    ).fetchone()
    if row is None:
        raise LifecycleError("no approval to paper_trading recorded for this version")
    return ensure_utc(row["decided_at"])


def _latest_passing_assessment(
    conn: psycopg.Connection[Any], strategy_id: str, version: str
) -> str | None:
    row = conn.execute(
        """SELECT assessment_id FROM paper_trading_assessments WHERE strategy_id=%s AND version=%s
           AND passed ORDER BY created_at DESC LIMIT 1""",
        (strategy_id, version),
    ).fetchone()
    return None if row is None else str(row["assessment_id"])


# --------------------------------------------------------------------------- permissions
def _resolve_policy(
    conn: psycopg.Connection[Any], risk_policy: tuple[str, int | None] | None
) -> RiskPolicy:
    if risk_policy is None:
        raise LifecycleError("issuing a trading permission requires a risk policy id[@version]")
    policy = get_policy(conn, risk_policy[0], risk_policy[1])
    if policy is None:
        raise LifecycleError(f"risk policy {risk_policy[0]}@{risk_policy[1] or 'latest'} not found")
    return policy


def _check_policy(
    conn: psycopg.Connection[Any], strategy_id: str, version: str, policy: RiskPolicy, mode: str
) -> None:
    spec = require_spec(conn, strategy_id, version)
    i = spec.instrument
    lim = policy.limits
    key = instrument_key(i.venue, i.market_type, i.symbol)
    if mode not in lim.allowed_modes:
        raise LifecycleError(
            f"risk policy {policy.policy_id}@{policy.version} does not allow {mode}"
        )
    if key not in lim.instruments:
        raise LifecycleError(f"risk policy {policy.policy_id}@{policy.version} does not list {key}")
    if lim.quote_asset != i.quote_asset:
        raise LifecycleError(f"risk policy quote asset {lim.quote_asset} != {i.quote_asset}")


def issue_permission(
    conn: psycopg.Connection[Any],
    approval: StrategyApproval,
    mode: str,
    policy: RiskPolicy,
    *,
    actor: Actor,
    now: datetime,
    validity: timedelta | None = None,
) -> TradingPermission:
    sid, ver = approval.strategy.strategy_id, approval.strategy.strategy_version
    spec = require_spec(conn, sid, ver)
    _check_policy(conn, sid, ver, policy, mode)
    valid = validity or (PAPER_VALIDITY if mode == "paper" else LIVE_VALIDITY)
    payload = {
        "schema_version": "1.0.0",
        "permission_id": new_id("perm"),
        "strategy": {"strategy_id": sid, "strategy_version": ver},
        "mode": mode,
        "instrument": spec.instrument.model_dump(mode="json"),
        "granted_at": to_iso_z(now),
        "expires_at": to_iso_z(now + valid),
        "risk_policy_id": policy.policy_id,
        "risk_policy_version": policy.version,
        "max_position_notional_quote": float(policy.limits.max_position_notional_quote),
        # schema minimum is 1; the guard applies min(permission, policy) anyway
        "max_leverage": max(1.0, float(policy.limits.max_leverage)),
        "approval_id": approval.approval_id,
        "revoked": False,
        "revoked_at": None,
        "revoked_reason": None,
        "provenance": provenance(
            PRODUCER,
            PRODUCER_VERSION,
            [
                {
                    "kind": "contract",
                    "ref": f"StrategyApproval:{approval.approval_id}",
                    "content_hash": None,
                    "retrieved_at": None,
                }
            ],
            created_at=now,
        ),
    }
    perm = from_payload(TradingPermission, payload)
    i = spec.instrument
    conn.execute(
        """INSERT INTO trading_permissions (permission_id, strategy_id, version, mode,
               instrument_id, approval_id, risk_policy_id, risk_policy_version, granted_at,
               expires_at, payload, created_by)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            perm.permission_id,
            sid,
            ver,
            mode,
            f"{i.venue}:{i.market_type}:{i.symbol}",
            approval.approval_id,
            policy.policy_id,
            policy.version,
            now,
            now + valid,
            Jsonb(to_payload(perm)),
            f"{actor.type}:{actor.id}",
        ),
    )
    contract_store.publish(conn, perm)
    contract_store.audit(
        conn,
        actor_type=actor.type,
        actor_id=actor.id,
        action="trading_permission_granted",
        subject_type="strategy_version",
        subject_id=f"{sid}@{ver}",
        details={
            "permission_id": perm.permission_id,
            "mode": mode,
            "approval_id": approval.approval_id,
            "risk_policy": f"{policy.policy_id}@{policy.version}",
        },
    )
    return perm


def _permission_from_row(row: dict[str, Any]) -> TradingPermission:
    payload = dict(row["payload"])
    if row.get("revoked_at") is not None:
        payload.update(
            revoked=True, revoked_at=to_iso_z(row["revoked_at"]), revoked_reason=row["reason"]
        )
    return from_payload(TradingPermission, payload)


_PERM_SQL = """SELECT p.permission_id, p.payload, p.strategy_id, p.version, p.mode, p.expires_at,
                      r.revoked_at, r.reason
               FROM trading_permissions p
               LEFT JOIN trading_permission_revocations r USING (permission_id)"""


def get_permission(conn: psycopg.Connection[Any], permission_id: str) -> TradingPermission | None:
    """Current state of a permission (grant + revocation). Engine 07 must use this, not a
    cached copy: the contract store holds the immutable grant only."""
    row = conn.execute(f"{_PERM_SQL} WHERE p.permission_id=%s", (permission_id,)).fetchone()
    return None if row is None else _permission_from_row(dict(row))


def list_permissions(
    conn: psycopg.Connection[Any],
    strategy_id: str | None = None,
    version: str | None = None,
    *,
    active_only: bool = False,
    now: datetime | None = None,
) -> list[TradingPermission]:
    now = ensure_utc(now) if now else system_clock()
    rows = conn.execute(
        f"""{_PERM_SQL}
            WHERE (%(s)s::text IS NULL OR p.strategy_id=%(s)s)
              AND (%(v)s::text IS NULL OR p.version=%(v)s)
              AND (NOT %(a)s OR (r.revoked_at IS NULL
                   AND p.granted_at <= %(n)s AND (p.expires_at IS NULL OR p.expires_at > %(n)s)))
            ORDER BY p.granted_at""",
        {"s": strategy_id, "v": version, "a": active_only, "n": now},
    ).fetchall()
    return [_permission_from_row(dict(r)) for r in rows]


def revoke_permissions(
    conn: psycopg.Connection[Any],
    strategy_id: str,
    version: str,
    reason: str,
    actor: Actor,
    *,
    now: datetime | None = None,
    permission_id: str | None = None,
) -> list[str]:
    """Revoke every unrevoked permission of the version (or one). Any actor may revoke."""
    now = ensure_utc(now) if now else system_clock()
    rows = conn.execute(
        """SELECT p.permission_id FROM trading_permissions p
           LEFT JOIN trading_permission_revocations r USING (permission_id)
           WHERE p.strategy_id=%s AND p.version=%s AND r.permission_id IS NULL
             AND (%s::text IS NULL OR p.permission_id=%s)""",
        (strategy_id, version, permission_id, permission_id),
    ).fetchall()
    out: list[str] = []
    for r in rows:
        pid = str(r["permission_id"])
        conn.execute(
            """INSERT INTO trading_permission_revocations (permission_id, revoked_at, reason,
                   actor_type, actor_id) VALUES (%s,%s,%s,%s,%s)""",
            (pid, now, reason, actor.type, actor.id),
        )
        contract_store.audit(
            conn,
            actor_type=actor.type,
            actor_id=actor.id,
            action="trading_permission_revoked",
            subject_type="trading_permission",
            subject_id=pid,
            details={"strategy": f"{strategy_id}@{version}", "reason": reason},
        )
        out.append(pid)
    return out

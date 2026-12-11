"""Paper-trading evidence: the interface Engine 07 must satisfy for ``paper_trading ->
human_approval``.

**Engine 07 contract** - while a strategy version holds a paper ``TradingPermission``, Engine 07
publishes (``quantlab.common.contract_store.publish``):

* one ``TradeOutcome`` per closed paper round trip: ``mode='paper'``, ``strategy`` = the exact
  strategy id + version of the permission;
* ``StrategyHealthReport`` records (``mode='paper'``, same exact strategy version) covering
  consecutive periods since the paper approval, with ``observed_metrics`` cumulative since the
  start of paper trading (``max_drawdown`` = paper max drawdown so far), ``expected_metrics``
  from the validation report, ``deviations`` with z-scores, ``status`` and
  ``recommended_action``.

:func:`collect_paper_evidence` reads them back; :func:`assess_paper_evidence` applies the
versioned :class:`~quantlab.validation.policy.PaperPolicy` (minimum duration and trade count,
health status, drawdown, deviation z-scores, expectancy not significantly negative). Only
evidence dated at/after the paper approval (``paper_since``) counts. The assessment is stored
in ``paper_trading_assessments`` and referenced by the approval (DB-enforced).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

import numpy as np
import psycopg
from psycopg.types.json import Jsonb

from quantlab.common import contract_store
from quantlab.common.hashing import new_id
from quantlab.common.timeutils import ensure_utc, to_iso_z
from quantlab.contracts import from_payload
from quantlab.contracts.generated.common_schema import Actor
from quantlab.contracts.generated.strategy_health_report_schema import StrategyHealthReport
from quantlab.contracts.generated.trade_outcome_schema import TradeOutcome
from quantlab.validation.policy import GateResult, PaperPolicy, compare


@dataclass(frozen=True)
class PaperTradingEvidence:
    strategy_id: str
    version: str
    paper_since: datetime  # decided_at of the approval to paper_trading
    trade_outcomes: Sequence[TradeOutcome] = ()
    health_reports: Sequence[StrategyHealthReport] = ()


@dataclass(frozen=True)
class PaperAssessment:
    assessment_id: str
    strategy_id: str
    version: str
    paper_since: datetime
    period_start: datetime | None
    period_end: datetime | None
    passed: bool
    gates: list[GateResult]
    evidence_refs: dict[str, list[str]] = field(default_factory=dict)


def _gate(  # noqa: PLR0917
    name: str, value: float | None, comparator: Any, threshold: float, kind: Any, details: str
) -> GateResult:
    ok = compare(value, comparator, threshold)
    return GateResult(name, ok, f"paper.{name}", value, threshold, comparator, details, kind)


def assess_paper_evidence(
    ev: PaperTradingEvidence, policy: PaperPolicy | None = None
) -> PaperAssessment:
    policy = policy or PaperPolicy()
    since = ensure_utc(ev.paper_since)
    foreign = [
        o.outcome_id
        for o in ev.trade_outcomes
        if (o.strategy.strategy_id, o.strategy.strategy_version) != (ev.strategy_id, ev.version)
        or str(o.mode) != "paper"
    ] + [
        r.report_id
        for r in ev.health_reports
        if (r.strategy.strategy_id, r.strategy.strategy_version) != (ev.strategy_id, ev.version)
        or str(r.mode) != "paper"
    ]
    trades = [
        o
        for o in ev.trade_outcomes
        if o.outcome_id not in foreign and ensure_utc(o.entry_time) >= since
    ]
    reports = sorted(
        (
            r
            for r in ev.health_reports
            if r.report_id not in foreign and ensure_utc(r.period.start) >= since
        ),
        key=lambda r: ensure_utc(r.period.end),
    )
    start = min((ensure_utc(r.period.start) for r in reports), default=None)
    end = max((ensure_utc(r.period.end) for r in reports), default=None)
    days = (end - since).total_seconds() / 86400 if end is not None else None
    pnl = np.asarray([o.net_pnl_quote for o in trades], dtype=float)
    t_stat = None
    if pnl.size >= 2 and float(np.std(pnl, ddof=1)) > 0:
        t_stat = float(np.mean(pnl) / (np.std(pnl, ddof=1) / math.sqrt(pnl.size)))
    latest = reports[-1] if reports else None
    dds = [
        r.observed_metrics.max_drawdown
        for r in reports
        if r.observed_metrics.max_drawdown is not None
    ]
    zs = [abs(d.z_score) for d in (latest.deviations if latest else []) if d.z_score is not None]
    halts = sum(
        1
        for r in reports
        if str(r.status) == "halted" or str(r.recommended_action) in ("pause", "retire")
    )
    gates = [
        _gate(
            "records_match_version",
            float(len(foreign)),
            "==",
            0,
            "integrity",
            "every supplied record is mode=paper for this exact strategy version",
        ),
        _gate(
            "duration_days",
            days,
            ">=",
            policy.min_days,
            "evidence",
            f"paper trading covered by health reports for >= {policy.min_days:g} days",
        ),
        _gate(
            "trade_count",
            float(len(trades)),
            ">=",
            policy.min_trades,
            "evidence",
            f">= {policy.min_trades} closed paper round trips",
        ),
        _gate(
            "latest_status_ok",
            1.0 if latest is not None and str(latest.status) in policy.ok_statuses else 0.0,
            "==",
            1,
            "quality",
            f"latest health status in {list(policy.ok_statuses)}",
        ),
        _gate(
            "no_halt_or_pause_recommendation",
            float(halts),
            "==",
            0,
            "quality",
            "no health report halted or recommended pause/retire",
        ),
        _gate(
            "max_drawdown",
            max(dds) if dds else None,
            "<=",
            policy.max_drawdown,
            "quality",
            f"paper max drawdown <= {policy.max_drawdown:.0%}",
        ),
        _gate(
            "max_abs_deviation_z",
            max(zs) if zs else 0.0,
            "<=",
            policy.max_abs_z,
            "quality",
            f"latest deviations from validated expectations within |z| <= {policy.max_abs_z:g}",
        ),
        _gate(
            "expectancy_t",
            t_stat,
            ">=",
            policy.min_expectancy_t,
            "quality",
            "mean net trade PnL not significantly negative (t >= -2)",
        ),
    ]
    return PaperAssessment(
        assessment_id=new_id("pta"),
        strategy_id=ev.strategy_id,
        version=ev.version,
        paper_since=since,
        period_start=start,
        period_end=end,
        passed=all(g.passed for g in gates),
        gates=gates,
        evidence_refs={
            "trade_outcomes": [o.outcome_id for o in trades],
            "health_reports": [r.report_id for r in reports],
            "ignored_foreign": foreign,
        },
    )


def collect_paper_evidence(
    conn: psycopg.Connection[Any], strategy_id: str, version: str, paper_since: datetime
) -> PaperTradingEvidence:
    """Paper ``TradeOutcome`` / ``StrategyHealthReport`` records of this exact version."""
    flt = {"strategy": {"strategy_id": strategy_id, "strategy_version": version}, "mode": "paper"}

    def load(contract: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT payload FROM contract_records WHERE contract_type=%s AND payload @> %s",
            (contract, Jsonb(flt)),
        ).fetchall()
        return [r["payload"] for r in rows]

    return PaperTradingEvidence(
        strategy_id,
        version,
        ensure_utc(paper_since),
        [from_payload(TradeOutcome, p) for p in load("TradeOutcome")],
        [from_payload(StrategyHealthReport, p) for p in load("StrategyHealthReport")],
    )


def record_assessment(
    conn: psycopg.Connection[Any], a: PaperAssessment, policy: PaperPolicy, actor: Actor
) -> str:
    conn.execute(
        """INSERT INTO paper_trading_assessments (assessment_id, strategy_id, version, paper_since,
               period_start, period_end, passed, gates, evidence_refs, policy, created_by)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            a.assessment_id,
            a.strategy_id,
            a.version,
            a.paper_since,
            a.period_start,
            a.period_end,
            a.passed,
            Jsonb([g.payload() for g in a.gates]),
            Jsonb(a.evidence_refs),
            Jsonb(asdict(policy)),
            f"{actor.type}:{actor.id}",
        ),
    )
    contract_store.audit(
        conn,
        actor_type=actor.type,
        actor_id=actor.id,
        action="paper_evidence_assessed",
        subject_type="strategy_version",
        subject_id=f"{a.strategy_id}@{a.version}",
        details={
            "assessment_id": a.assessment_id,
            "passed": a.passed,
            "failed_gates": [g.gate for g in a.gates if not g.passed],
            "period": [
                None if a.period_start is None else to_iso_z(a.period_start),
                None if a.period_end is None else to_iso_z(a.period_end),
            ],
        },
    )
    return a.assessment_id

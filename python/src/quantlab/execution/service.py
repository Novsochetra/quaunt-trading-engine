"""Paper trading entry points: ``paper_run`` (historical replay) and ``paper_step`` (latest bar).

``paper_run`` replays real historical bars one by one through the full live workflow
(:class:`~quantlab.execution.engine.ExecutionEngine`), with the simulated "now" of each cycle
= bar close + latency. The session id is derived from the run arguments, so re-running the same
command after a crash resumes after the last fully processed bar (cursor) and every step is
idempotent - no duplicate signals, requests or orders.

``paper_step`` is the cron-able forward mode: it processes every closed bar since the last
cycle at the venue (fills, stops, funding) and makes a decision on the latest closed bar only.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg

from quantlab.common.config import Settings
from quantlab.common.db import connect
from quantlab.common.hashing import deterministic_id
from quantlab.common.timeutils import ensure_utc, interval_delta, to_iso_z
from quantlab.contracts.generated.strategy_specification_schema import StrategySpecification
from quantlab.execution import journal
from quantlab.execution.engine import CycleResult, EngineConfig, ExecutionEngine
from quantlab.execution.journal import Session
from quantlab.execution.paper import PaperExchange
from quantlab.execution.reports import HealthResult, strategy_health_report
from quantlab.execution.router import MarketView
from quantlab.execution.venue import ExchangeAdapter
from quantlab.sim import CostModel, InstrumentSpec, SlippageParams, instrument_spec
from quantlab.strategy.data import StrategyData, instrument_id_of

VenueFactory = Callable[[Session, InstrumentSpec, CostModel], ExchangeAdapter]
DEFAULT_LATENCY_MS = 500
HEALTH_PERIOD = timedelta(days=7)


def publish_health_reports(
    conn: psycopg.Connection[Any],
    session: Session,
    until: datetime,
    data_dir: Path,
    *,
    every: timedelta = HEALTH_PERIOD,
    include_partial: bool = True,
) -> list[HealthResult]:
    """Periodic, cumulative ``StrategyHealthReport``s of a session (Engine 06 paper evidence):
    one for ``[window_start, window_start + k*every)`` at every period boundary up to ``until``
    (already published periods are skipped), plus ``[window_start, until)`` if
    ``include_partial``. Observed metrics are cumulative since the session start."""
    if session.window_start is None:
        return []
    start = ensure_utc(session.window_start)
    until = ensure_utc(until)
    bounds: list[datetime] = []
    b = start + every
    while b <= until:
        bounds.append(b)
        b += every
    if include_partial and (not bounds or bounds[-1] < until):
        bounds.append(until)
    out: list[HealthResult] = []
    for end in bounds:
        done = conn.execute(
            """SELECT 1 FROM strategy_health_reports
               WHERE session_id=%s AND period_start=%s AND period_end=%s""",
            (session.session_id, start, end),
        ).fetchone()
        if done is None:
            out.append(strategy_health_report(conn, session, start, end, data_dir))
    return out


def _spec_json(inst: InstrumentSpec) -> dict[str, Any]:
    return {
        "instrument_id": inst.instrument_id,
        "tick_size": str(inst.tick_size),
        "lot_size": str(inst.lot_size),
        "min_qty": str(inst.min_qty),
        "min_notional": str(inst.min_notional),
        "is_perpetual": inst.is_perpetual,
        "shortable": inst.shortable,
    }


def _spec_from(d: dict[str, Any]) -> InstrumentSpec:
    return InstrumentSpec(
        d["instrument_id"],
        Decimal(d["tick_size"]),
        Decimal(d["lot_size"]),
        Decimal(d["min_qty"]),
        Decimal(d["min_notional"]),
        bool(d["is_perpetual"]),
        bool(d["shortable"]),
    )


def session_costs(session: Session) -> CostModel:
    return CostModel.from_assumptions(
        session.config["costs"], SlippageParams(**session.config["slippage_params"])
    )


def session_instrument(session: Session) -> InstrumentSpec:
    return _spec_from(session.config["instrument_spec"])


def new_session(
    spec: StrategySpecification,
    params_hash: str,
    *,
    kind: str,
    capital: Decimal,
    latency_ms: int,
    label: str,
    window_start: datetime,
    window_end: datetime | None,
    instrument: InstrumentSpec | None = None,
    costs: CostModel | None = None,
) -> Session:
    inst = instrument or instrument_spec(instrument_id_of(spec))
    cost_model = costs or CostModel.from_assumptions(spec.cost_assumptions)
    natural = [
        spec.strategy_id,
        spec.version,
        "paper",
        kind,
        label,
        str(capital),
        latency_ms,
        None if kind == "forward" else to_iso_z(window_start),
        None if window_end is None else to_iso_z(window_end),
    ]
    sid = deterministic_id("xs", *natural)
    config = {
        "label": label,
        "instrument": spec.instrument.model_dump(mode="json"),
        "instrument_spec": _spec_json(inst),
        "costs": cost_model.assumptions(),
        "slippage_params": cost_model.config()["slippage_params"],
    }
    return Session(
        session_id=sid,
        strategy_id=spec.strategy_id,
        strategy_version=spec.version,
        mode="paper",
        kind=kind,
        instrument_id=instrument_id_of(spec),
        timeframe=spec.timeframe,
        venue_account_id=f"paper:{sid}",
        initial_capital=capital,
        latency_ms=latency_ms,
        params_hash=params_hash,
        config=config,
        window_start=ensure_utc(window_start),
        window_end=None if window_end is None else ensure_utc(window_end),
        status="active",
        halt_reason=None,
        last_bar_close_time=None,
    )


def paper_venue(
    session: Session, inst: InstrumentSpec, costs: CostModel, database_url: str
) -> PaperExchange:
    return PaperExchange(
        database_url,
        session.venue_account_id,
        inst,
        costs,
        session.initial_capital,
        fee_asset=session.instrument.quote_asset,
        bar_seconds=interval_delta(session.timeframe).total_seconds(),
    )


@dataclass
class RunSummary:
    session: Session
    cycles: list[CycleResult]
    health: HealthResult | None

    def to_json(self) -> dict[str, Any]:
        outcomes: dict[str, int] = {}
        for c in self.cycles:
            outcomes[c.outcome] = outcomes.get(c.outcome, 0) + 1
        h = self.health
        return {
            "session_id": self.session.session_id,
            "status": self.session.status,
            "halt_reason": self.session.halt_reason,
            "cycles": len(self.cycles),
            "cycle_outcomes": outcomes,
            "health": None
            if h is None
            else {
                "report_id": h.report.report_id,
                "status": h.report.status,
                "recommended_action": h.report.recommended_action,
                "observed": h.report.observed_metrics.model_dump(mode="json"),
                "expected_source": h.expected_source,
                "attribution": h.attribution,
                "deviations": [d.model_dump(mode="json") for d in h.report.deviations],
                "feedback_tasks": [t.title for t in h.tasks],
                "execution_quality": h.quality.model_dump(mode="json", exclude={"provenance"}),
            },
        }


def _engine(  # noqa: PLR0917
    conn: psycopg.Connection[Any],
    session: Session,
    mv: MarketView,
    database_url: str,
    settings: Settings,
    data_dir: Path,
    venue_factory: VenueFactory | None,
    config: EngineConfig | None,
) -> ExecutionEngine:
    inst, costs = session_instrument(session), session_costs(session)
    venue = (
        venue_factory(session, inst, costs)
        if venue_factory is not None
        else paper_venue(session, inst, costs, database_url)
    )
    return ExecutionEngine(
        conn,
        session,
        mv,
        venue,
        instrument=inst,
        costs=costs,
        settings=settings,
        data_dir=data_dir,
        database_url=database_url,
        config=config,
    )


def _close(engine: ExecutionEngine | None) -> None:
    close = getattr(engine.venue, "close", None) if engine is not None else None
    if callable(close):
        close()


def paper_run(
    database_url: str,
    spec: StrategySpecification,
    data: StrategyData,
    start: datetime,
    end: datetime,
    *,
    settings: Settings,
    data_dir: Path,
    capital: Decimal = Decimal(100_000),
    latency_ms: int = DEFAULT_LATENCY_MS,
    label: str = "default",
    actor: str = "system:engine07.paper_run",
    venue_factory: VenueFactory | None = None,
    config: EngineConfig | None = None,
    max_cycles: int | None = None,
    report: bool = True,
) -> RunSummary:
    """Replay [start, end) bar by bar through the live workflow (resumable, idempotent)."""
    start, end = ensure_utc(start), ensure_utc(end)
    latency = timedelta(milliseconds=latency_ms)
    if latency >= interval_delta(spec.timeframe):
        raise ValueError("latency must be shorter than one bar")
    mv = MarketView.build(spec, data)
    conn = connect(database_url, autocommit=True)
    engine: ExecutionEngine | None = None
    try:
        with conn.transaction():
            session = journal.ensure_session(
                conn,
                new_session(
                    spec,
                    mv.phash,
                    kind="replay",
                    capital=capital,
                    latency_ms=latency_ms,
                    label=label,
                    window_start=start,
                    window_end=end,
                ),
                actor,
            )
        engine = _engine(conn, session, mv, database_url, settings, data_dir, venue_factory, config)
        cycles: list[CycleResult] = []
        for i in mv.window(start, end):
            cursor = engine.session.last_bar_close_time
            if cursor is not None and mv.close_time(i) <= cursor:
                continue  # resume after the last fully processed bar
            if max_cycles is not None and len(cycles) >= max_cycles:
                break
            cycles.append(engine.process_bar(i, mv.close_time(i) + latency))
            engine._reload()
        session = engine._reload()
        finished = session.last_bar_close_time is not None and (
            max_cycles is None or len(cycles) < max_cycles
        )
        health = None
        if finished:
            with conn.transaction():
                journal.complete_session(conn, session.session_id)
            session = engine._reload()
            if report:
                results = publish_health_reports(conn, session, end, data_dir)
                health = results[-1] if results else None
        return RunSummary(session, cycles, health)
    finally:
        _close(engine)
        conn.close()


def paper_step(
    database_url: str,
    spec: StrategySpecification,
    data: StrategyData,
    now: datetime,
    *,
    settings: Settings,
    data_dir: Path,
    capital: Decimal = Decimal(100_000),
    latency_ms: int = DEFAULT_LATENCY_MS,
    label: str = "default",
    actor: str = "system:engine07.paper_step",
    venue_factory: VenueFactory | None = None,
    config: EngineConfig | None = None,
) -> RunSummary:
    """Forward paper trading: process the latest closed bar once (safe to run repeatedly)."""
    now = ensure_utc(now)
    mv = MarketView.build(spec, data)
    conn = connect(database_url, autocommit=True)
    engine: ExecutionEngine | None = None
    try:
        with conn.transaction():
            session = journal.ensure_session(
                conn,
                new_session(
                    spec,
                    mv.phash,
                    kind="forward",
                    capital=capital,
                    latency_ms=latency_ms,
                    label=label,
                    window_start=now,
                    window_end=None,
                ),
                actor,
            )
        engine = _engine(conn, session, mv, database_url, settings, data_dir, venue_factory, config)
        latest = mv.latest_index(now)
        cycles: list[CycleResult] = []
        if latest is None:
            return RunSummary(session, cycles, None)
        cursor = session.last_bar_close_time
        todo = (
            [latest]
            if cursor is None
            else [i for i in range(latest + 1) if mv.close_time(i) > cursor]
        )
        for i in todo:
            cycles.append(engine.process_bar(i, now, decide=i == latest))
        session = engine._reload()
        done = publish_health_reports(
            conn, session, mv.close_time(latest), data_dir, include_partial=False
        )
        return RunSummary(session, cycles, done[-1] if done else None)
    finally:
        _close(engine)
        conn.close()

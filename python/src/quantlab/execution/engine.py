"""The execution workflow for one closed bar of one session (master plan §12):

```text
recover unresolved orders -> venue processes the bar (paper: fills / stops / funding)
-> sync journal from venue -> rebuild account, reconcile (mismatch => halt), record equity,
   trade outcomes, circuit breaker
-> Signal Router (Engine 05 decision on the closed bar)
-> Strategy Permission Checker (exact version + mode; revoked / expired => no order)
-> Data freshness -> Regime constraints -> session state (halted => exits only)
-> Position Sizer -> Pre-Trade Risk Guard (quantlab.risk.assess_and_record, persisted)
-> Order Manager (idempotent; journal first, then venue) -> next bar: fill, reconcile, record
```

Every step's outcome is written to ``execution_events`` (complete audit trail). No order can
be created without an approved, persisted ``RiskAssessment`` for that exact request (code path
+ database trigger) and an existing, unrevoked ``TradingPermission`` of the same mode.

Circuit breaker: forward (real-time) sessions call :func:`quantlab.risk.run_circuit_breaker`,
which engages the global kill switch. Historical replays must not engage the live system's
kill switch, so a trip halts the replay session instead (entries blocked, exits allowed).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg

from quantlab.common.config import Settings
from quantlab.common.hashing import deterministic_id
from quantlab.common.timeutils import ensure_utc, interval_delta, to_iso_z
from quantlab.contracts import from_payload
from quantlab.contracts.generated.common_schema import Actor
from quantlab.contracts.generated.execution_request_schema import ExecutionRequest
from quantlab.contracts.generated.trading_permission_schema import TradingPermission
from quantlab.execution import journal
from quantlab.execution.accounting import (
    AccountState,
    position_snapshot,
    position_view,
    rebuild_account,
    reconcile,
    trade_outcome,
)
from quantlab.execution.journal import OrderRow, Session
from quantlab.execution.orders import OrderManager, client_order_id, open_protective
from quantlab.execution.paper import PaperExchange
from quantlab.execution.permissions import PermissionGrant, check_grant, find_permission
from quantlab.execution.router import MarketView, check_freshness, check_regime, route_signal
from quantlab.execution.sizing import size_entry, stop_loss_price
from quantlab.execution.venue import ExchangeAdapter, OrderIntent
from quantlab.risk import (
    EquityPoint,
    MarketQuote,
    RiskContext,
    RiskPolicy,
    assess_and_record,
    circuit_breaker,
    compute_state,
    engage,
    failed_checks,
    get_policy,
    read_kill_switch,
    run_circuit_breaker,
)
from quantlab.sim import CostModel, InstrumentSpec, decimal_str, to_decimal
from quantlab.strategy.signals import store_signal

RECONCILIATION_ACTOR = Actor(type="system", id="engine07.execution.reconciliation")


@dataclass(frozen=True)
class EngineConfig:
    max_submit_attempts: int = 3
    reconcile_qty_tolerance: Decimal = Decimal(0)
    reconcile_cash_tolerance: Decimal = Decimal("0.000001")
    # A reconciliation mismatch worth more than this (quote, |qty diff| x mark) also engages the
    # global kill switch through the risk API.
    kill_switch_mismatch_quote: Decimal = Decimal("1000")


@dataclass
class CycleResult:
    bar_close_time: datetime
    outcome: str  # processed | data_gap | hold | blocked | rejected | ordered | halted
    action: str | None = None
    reasons: list[str] = field(default_factory=list)
    orders: list[str] = field(default_factory=list)


class ExecutionEngine:
    def __init__(
        self,
        conn: psycopg.Connection[Any],
        session: Session,
        mv: MarketView,
        venue: ExchangeAdapter,
        *,
        instrument: InstrumentSpec,
        costs: CostModel,
        settings: Settings,
        data_dir: Path,
        database_url: str,
        config: EngineConfig | None = None,
    ) -> None:
        if venue.mode != session.mode:
            raise ValueError(f"{venue.mode} venue cannot serve a {session.mode} session")
        self.conn = conn
        self.session = session
        self.mv = mv
        self.venue = venue
        self.instrument = instrument
        self.costs = costs
        self.settings = settings
        self.data_dir = data_dir
        self.database_url = database_url
        self.config = config or EngineConfig()
        self.orders = OrderManager(
            conn, venue, session, max_attempts=self.config.max_submit_attempts
        )
        self.bar_seconds = interval_delta(session.timeframe).total_seconds()
        self.key = session.instrument_id
        self._equity_points = self._load_equity_points()

    # ---- helpers -------------------------------------------------------------------------
    def _event(self, event_type: str, severity: str, at: datetime, **kw: Any) -> None:
        journal.record_event(self.conn, self.session.session_id, event_type, severity, at, **kw)

    def _reload(self) -> Session:
        s = journal.get_session(self.conn, self.session.session_id)
        assert s is not None
        self.session = s
        return s

    def _initial_point(self) -> EquityPoint:
        """The account is deemed funded with ``initial_capital`` at 00:00 UTC of its start day
        (gives the daily-loss monitor a start-of-day equity from the first day on)."""
        assert self.session.window_start is not None
        day0 = datetime.combine(ensure_utc(self.session.window_start).date(), time(0), tzinfo=UTC)
        return EquityPoint(day0, self.session.initial_capital)

    def _load_equity_points(self) -> list[EquityPoint]:
        rows = journal.session_equity(self.conn, self.session.session_id)
        return [self._initial_point()] + [
            EquityPoint(r["bar_close_time"], Decimal(r["equity"])) for r in rows
        ]

    def _grant(self) -> tuple[PermissionGrant | None, RiskPolicy | None]:
        grant = find_permission(
            self.conn,
            self.session.strategy_id,
            self.session.strategy_version,
            self.session.mode,
            self.session.instrument,
        )
        if grant is None:
            return None, None
        p = grant.permission
        return grant, get_policy(self.conn, p.risk_policy_id, p.risk_policy_version)

    # ---- the cycle -----------------------------------------------------------------------
    def process_bar(self, i: int, now: datetime, *, decide: bool = True) -> CycleResult:
        now = ensure_utc(now)
        bar = self.mv.bar(i)
        close = self.mv.close_time(i)
        if bar is None:
            with self.conn.transaction():
                self._event("data_gap", "warning", now, bar_close_time=close)
                journal.set_cursor(self.conn, self.session.session_id, close)
            return CycleResult(close, "data_gap", reasons=["bar missing (not filled)"])
        # 0-2: recovery, venue progress, journal sync
        self.orders.recover(now)
        if isinstance(self.venue, PaperExchange):
            self.venue.advance(bar, self.mv.ctx(i - 1), self.mv.funding_due(bar))
        self.orders.sync(now)
        # 3: accounting, reconciliation, equity, outcomes
        with self.conn.transaction():
            state = rebuild_account(self.conn, self.session, self.costs, self.bar_seconds)
            open_cids = {
                o.client_order_id
                for o in journal.session_orders(self.conn, self.session.session_id, open_only=True)
                if o.status != "new"
            }
            rec = reconcile(
                state,
                self.venue.account(),
                self.key,
                open_cids,
                qty_tolerance=self.config.reconcile_qty_tolerance,
                cash_tolerance=self.config.reconcile_cash_tolerance,
            )
            snap = position_snapshot(self.session, state, rec, bar.close, now, self.mv.source_refs)
            journal.insert_position(self.conn, self.session.session_id, snap, rec.venue_qty)
            self._record_equity(state, bar, i)
            stored = journal.outcome_count(self.conn, self.session.session_id)
            for t in state.trades[stored:]:  # trades are rebuilt in order; store new ones only
                journal.insert_outcome(
                    self.conn,
                    self.session.session_id,
                    trade_outcome(self.session, t, self.mv.source_refs),
                )
            if not rec.reconciled:
                self._on_mismatch(rec, bar.close, now, close)
        session = self._reload()
        grant, policy = self._grant()
        if policy is not None and session.status == "active":
            self._breaker(policy, now, close)
            session = self._reload()
        if not rec.reconciled:
            with self.conn.transaction():
                journal.set_cursor(self.conn, session.session_id, close)
            return CycleResult(close, "halted", reasons=[f"reconciliation: {rec.diff}"])
        if not decide:
            with self.conn.transaction():
                journal.set_cursor(self.conn, session.session_id, close)
            return CycleResult(close, "processed")
        result = self._decide(i, now, state, snap, grant, policy)
        with self.conn.transaction():
            journal.set_cursor(self.conn, session.session_id, close)
        return result

    def _record_equity(self, state: AccountState, bar: Any, i: int) -> None:
        prev_pos = Decimal(0)
        rows = self.conn.execute(
            """SELECT position FROM execution_equity WHERE session_id=%s AND bar_close_time < %s
               ORDER BY bar_close_time DESC LIMIT 1""",
            (self.session.session_id, bar.close_time),
        ).fetchone()
        if rows is not None:
            prev_pos = Decimal(rows["position"])
        traded_in_bar = self.conn.execute(
            """SELECT 1 FROM fills WHERE session_id=%s AND filled_at >= %s AND filled_at <= %s
               LIMIT 1""",
            (self.session.session_id, bar.open_time, bar.close_time),
        ).fetchone()
        p = state.portfolio
        equity = p.equity(bar.close)
        exists = self.conn.execute(
            "SELECT 1 FROM execution_equity WHERE session_id=%s AND bar_close_time=%s",
            (self.session.session_id, bar.close_time),
        ).fetchone()
        journal.insert_equity(
            self.conn,
            self.session.session_id,
            {
                "bar_open_time": bar.open_time,
                "bar_close_time": bar.close_time,
                "mark_price": bar.close,
                "equity": equity,
                "cash": p.cash,
                "position": p.position,
                "in_market": prev_pos != 0 or p.position != 0 or traded_in_bar is not None,
                "fees_cum": p.fees_paid,
                "slippage_cum": p.slippage_paid,
                "funding_cum": p.funding_paid,
                "traded_notional_cum": p.traded_notional,
            },
        )
        if exists is None:
            self._equity_points.append(EquityPoint(bar.close_time, equity))

    def _on_mismatch(self, rec: Any, mark: Decimal, now: datetime, close: datetime) -> None:
        reason = f"position reconciliation mismatch: {rec.diff}"
        self._event(
            "reconciliation_mismatch", "critical", now, bar_close_time=close, details=rec.details
        )
        journal.halt_session(self.conn, self.session.session_id, reason, now)
        venue_qty = rec.venue_qty if rec.venue_qty is not None else Decimal(0)
        exposure = abs(venue_qty - rec.internal_qty) * mark
        if exposure > self.config.kill_switch_mismatch_quote:
            engage(
                self.conn,
                RECONCILIATION_ACTOR,
                f"{reason} (|diff| x mark = {exposure} > {self.config.kill_switch_mismatch_quote})",
                now,
            )

    def _breaker(self, policy: RiskPolicy, now: datetime, close: datetime) -> None:
        points = self._equity_points
        decision = circuit_breaker(points, now, policy.limits)
        if not decision.trip:
            return
        with self.conn.transaction():
            self._event(
                "circuit_breaker_trip",
                "critical",
                now,
                bar_close_time=close,
                details={"reasons": list(decision.reasons), "kind": self.session.kind},
            )
            if self.session.kind == "replay":
                journal.halt_session(
                    self.conn,
                    self.session.session_id,
                    "circuit breaker (replay => session halt, global kill switch untouched): "
                    + "; ".join(decision.reasons),
                    now,
                )
        if self.session.kind == "forward":
            run_circuit_breaker(self.database_url, self.data_dir, points, now, policy)

    # ---- decision path -------------------------------------------------------------------
    def _decide(  # noqa: PLR0917
        self,
        i: int,
        now: datetime,
        state: AccountState,
        snap: Any,
        grant: PermissionGrant | None,
        policy: RiskPolicy | None,
    ) -> CycleResult:
        mv, s = self.mv, self.session
        bar = mv.bar(i)
        assert bar is not None
        close = bar.close_time
        pv = position_view(state, i, bar.close, mv.index_of_open, mv.index_of_close)
        routed = route_signal(mv, i, pv, mode=s.mode, scope=s.session_id, generated_at=now)
        d = routed.decision
        if routed.signal is None:
            with self.conn.transaction():
                self._event(
                    "signal",
                    "info",
                    now,
                    bar_close_time=close,
                    details={"action": "hold", "reason": d.reason, "block": routed.note},
                )
            return CycleResult(close, "hold", "hold", [d.reason])
        sig = routed.signal
        with self.conn.transaction():
            exists = self.conn.execute(
                "SELECT 1 FROM strategy_signals WHERE idempotency_key=%s", (sig.idempotency_key,)
            ).fetchone()
            if exists is None:
                store_signal(self.conn, sig)
            self._event(
                "signal",
                "info",
                now,
                bar_close_time=close,
                subject_id=sig.signal_id,
                details={
                    "action": d.action,
                    "target_exposure": d.target_exposure,
                    "reason": d.reason,
                    "rule_ids": list(d.rule_ids),
                },
            )

        def blocked(
            step: str, reasons: list[str], details: dict[str, Any] | None = None
        ) -> CycleResult:
            with self.conn.transaction():
                self._event(
                    f"blocked_{step}",
                    "warning",
                    now,
                    bar_close_time=close,
                    subject_id=sig.signal_id,
                    details={"reasons": reasons, "action": d.action, **(details or {})},
                )
            return CycleResult(close, "blocked", d.action, [f"{step}: {r}" for r in reasons])

        # permission (exact version, mode, validity, approval)
        chk = check_grant(
            grant,
            strategy_id=s.strategy_id,
            strategy_version=s.strategy_version,
            mode=s.mode,
            now=now,
            wind_down=not d.is_entry and state.position != 0,
        )
        if not chk.ok or grant is None:
            return blocked("permission", list(chk.reasons))
        if policy is None:
            return blocked("permission", ["risk policy named by the permission not found"])
        # data freshness
        fr = check_freshness(mv, i, now, float(policy.limits.max_data_age_seconds))
        if not fr.ok:
            return blocked("data_freshness", list(fr.reasons), fr.details)
        # regime constraints
        rg = check_regime(mv, i, d)
        if not rg.ok:
            return blocked("regime", list(rg.reasons), rg.details)
        # session state
        if self._reload().status != "active" and d.is_entry:
            return blocked(
                "session", [f"session {self.session.status}: {self.session.halt_reason}"]
            )
        # sizing
        mark = bar.close
        open_orders = journal.session_orders(self.conn, s.session_id, open_only=True)
        cancels: list[OrderRow] = []
        stop_distance = None if d.stop_distance is None else to_decimal(d.stop_distance)
        if d.is_entry:
            side = "buy" if d.action == "enter_long" else "sell"
            equity = state.equity(mark)
            size = size_entry(
                d.target_exposure, equity, mark, self.instrument, policy, grant.permission, self.key
            )
            if size.skipped_reason is not None:
                return blocked(
                    "sizing", [size.skipped_reason], {"raw_quantity": str(size.raw_quantity)}
                )
            qty, purpose, reduce_only, reason = size.quantity, "entry", False, "signal"
            stop_px = stop_loss_price(side, mark, stop_distance, self.instrument)
            sizing = {"capped_by": list(size.capped_by), "raw_quantity": str(size.raw_quantity)}
        else:
            if state.position == 0:
                return blocked("sizing", ["no position to exit"])
            side = "sell" if state.position > 0 else "buy"
            qty, purpose, reduce_only, reason = abs(state.position), "exit", True, d.exit_reason
            stop_px, stop_distance = None, None
            cancels = open_protective(open_orders)
            sizing = {"cancel_protective": [o.client_order_id for o in cancels]}
        cid = client_order_id(s.session_id, sig.idempotency_key, purpose)
        existing = journal.get_request_by_key(self.conn, cid)
        if existing is not None:  # cycle re-run after a crash: never evaluate / order twice
            order = journal.get_order_by_cid(self.conn, cid)
            if existing["decision"] != "approve" or order is None:
                return CycleResult(close, "rejected", d.action, ["already evaluated: rejected"])
            return CycleResult(close, "ordered", d.action, ["already ordered"], [order.order_id])
        request = self._request(
            sig.signal_id, cid, grant.permission, side, qty, reduce_only, stop_px, now
        )
        ctx = self._context(now, snap, open_orders, cancels, grant, policy, stop_px, mark, close)
        intent = OrderIntent(
            client_order_id=cid,
            instrument_id=self.key,
            side=side,  # type: ignore[arg-type]
            quantity=qty,
            order_type="market",
            reduce_only=reduce_only,
            purpose=purpose,  # type: ignore[arg-type]
            submitted_at=now,
            reason=reason,
            stop_distance=stop_distance,
        )
        with self.conn.transaction():
            assessment = assess_and_record(
                self.conn, request, ctx, policy, data_dir=self.data_dir, settings=self.settings
            )
            approved = request.model_copy(update={"risk_assessment_id": assessment.assessment_id})
            journal.insert_request(
                self.conn,
                approved,
                session_id=s.session_id,
                purpose=purpose,
                decision=assessment.decision,
                decision_price=mark,
                stop_distance=stop_distance,
                regime_label=routed.regime_label,
                reason=reason,
            )
            if assessment.decision != "approve":
                self._event(
                    "risk_rejected",
                    "warning",
                    now,
                    bar_close_time=close,
                    subject_id=request.request_id,
                    details={"failed_checks": failed_checks(assessment), "sizing": sizing},
                )
                return CycleResult(close, "rejected", d.action, failed_checks(assessment))
            self._event(
                "risk_approved",
                "info",
                now,
                bar_close_time=close,
                subject_id=request.request_id,
                details={"assessment_id": assessment.assessment_id, "sizing": sizing},
            )
            order, _ = journal.insert_order(
                self.conn,
                order_id=deterministic_id("ord", cid),
                client_order_id=cid,
                request_id=request.request_id,
                session_id=s.session_id,
                mode=s.mode,
                purpose=purpose,
                side=side,
                order_type="market",
                quantity=qty,
                reduce_only=reduce_only,
                at=now,
            )
        for o in cancels:  # replace the protective stop by the exit order
            self.orders.cancel(o, now)
        order = self.orders.send(order, intent, now)
        return CycleResult(close, "ordered", d.action, [], [order.order_id])

    def _request(  # noqa: PLR0917
        self,
        signal_id: str,
        cid: str,
        permission: TradingPermission,
        side: str,
        qty: Decimal,
        reduce_only: bool,
        stop_px: Decimal | None,
        now: datetime,
    ) -> ExecutionRequest:
        s = self.session
        return from_payload(
            ExecutionRequest,
            {
                "schema_version": "1.0.0",
                "request_id": deterministic_id("xreq", cid),
                "signal_id": signal_id,
                "strategy": {"strategy_id": s.strategy_id, "strategy_version": s.strategy_version},
                "permission_id": permission.permission_id,
                "mode": s.mode,
                "instrument": s.config["instrument"],
                "side": side,
                "order_type": "market",
                "quantity": decimal_str(qty),
                "limit_price": None,
                "reduce_only": reduce_only,
                "stop_loss_price": None if stop_px is None else decimal_str(stop_px),
                "idempotency_key": cid,
                "risk_assessment_id": None,
                "created_at": to_iso_z(now),
                "provenance": journal.prov(
                    [
                        {"kind": "contract", "ref": f"StrategySignal:{signal_id}"},
                        {
                            "kind": "contract",
                            "ref": f"TradingPermission:{permission.permission_id}",
                        },
                    ],
                    at=now,
                ),
            },
        )

    def _context(  # noqa: PLR0917
        self,
        now: datetime,
        snap: Any,
        open_orders: list[OrderRow],
        cancels: list[OrderRow],
        grant: PermissionGrant,
        policy: RiskPolicy,
        stop_px: Decimal | None,
        mark: Decimal,
        close: datetime,
    ) -> RiskContext:
        policy_limits = policy.limits
        st = compute_state(self._equity_points, now, policy_limits)
        window_start = now.timestamp() - policy_limits.duplicate_window_seconds
        cancel_ids = {o.order_id for o in cancels}
        recent = {
            o.client_order_id: o.created_at
            for o in journal.session_orders(self.conn, self.session.session_id)
            if o.created_at.timestamp() >= window_start
        }
        ks = read_kill_switch(self.conn, self.data_dir)
        return RiskContext(
            now=now,
            equity_quote=st.equity_quote,
            peak_equity_quote=st.peak_equity_quote,
            day_pnl_quote=st.day_pnl_quote,
            day_pnl_utc_date=st.day_pnl_utc_date,
            positions=(snap,),
            open_orders=tuple(
                journal.order_record(self.conn, o)
                for o in open_orders
                if o.order_id not in cancel_ids
            ),
            recent_order_keys=recent,
            market={self.key: MarketQuote(mark_price=mark, as_of=close)},
            exchange_connected=self.venue.ping(),
            kill_switch_engaged=ks.engaged,
            permission=grant.permission,
            approval=grant.approval,
            stop_loss_price=stop_px,
        )

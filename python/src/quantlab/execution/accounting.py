"""Portfolio accounting from the journal, position reconciliation and trade outcomes.

The internal account state is **rebuilt from the journal** (fills + funding in venue sequence)
with the simulator's own :class:`quantlab.sim.Portfolio`, so attribution identities are the
backtest's (per round trip ``gross = net + fees + slippage + funding``; account
``equity - initial = sum(net of closed trades) + unrealized``). Nothing is held in memory between
cycles, which makes crash recovery a plain re-run.

Reconciliation compares this internal state with the venue's own state (position per
instrument, cash, set of working client order ids). Any difference => ``reconciled = false``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

import psycopg

from quantlab.common.hashing import deterministic_id
from quantlab.common.timeutils import to_iso_z
from quantlab.contracts import from_payload
from quantlab.contracts.generated.position_snapshot_schema import PositionSnapshot
from quantlab.contracts.generated.trade_outcome_schema import TradeOutcome
from quantlab.execution import journal
from quantlab.execution.journal import Session
from quantlab.execution.venue import VenueAccount
from quantlab.sim import CostModel, Fill, Portfolio, TradeRecord, decimal_str
from quantlab.strategy.base import PositionView

ZERO = Decimal(0)


@dataclass
class AccountState:
    portfolio: Portfolio
    trades: list[TradeRecord]

    @property
    def position(self) -> Decimal:
        return self.portfolio.position

    @property
    def cash(self) -> Decimal:
        return self.portfolio.cash

    def equity(self, mark: Decimal) -> Decimal:
        return self.portfolio.equity(mark)

    @property
    def realized_pnl(self) -> Decimal:
        return sum((t.net_pnl for t in self.trades), start=ZERO)


def rebuild_account(
    conn: psycopg.Connection[Any], session: Session, costs: CostModel, bar_seconds: float
) -> AccountState:
    p = Portfolio(session.initial_capital, costs)
    events: list[tuple[int, dict[str, Any], bool]] = [
        (int(f["sequence"]), f, True) for f in journal.session_fills(conn, session.session_id)
    ]
    events += [
        (int(f["sequence"]), f, False) for f in journal.session_funding(conn, session.session_id)
    ]
    for _, row, is_fill in sorted(events, key=lambda e: e[0]):
        if not is_fill:
            p.apply_funding(Decimal(row["price"]), Decimal(row["rate"]))
            continue
        fill = Fill(
            order_id=row["order_id"],
            time=row["filled_at"],
            side=row["side"],
            qty=Decimal(row["quantity"]),
            price=Decimal(row["price"]),
            reference_price=Decimal(row["reference_price"]),
            liquidity=row["liquidity"],
            fee=Decimal(row["fee"]),
            slippage_cost=Decimal(row["slippage_cost"]),
            slippage_bps=float(row["slippage_bps"]),
            purpose=row["purpose"],
            reason=str(row["reason"]) if row["purpose"] in ("entry", "exit") else row["purpose"],
            signal_id=row["signal_id"],
        )
        p.apply_fill(
            fill,
            bar_seconds,
            {"regime_label": row["regime_label"], "request_id": row["request_id"]},
        )
    return AccountState(p, list(p.trades))


@dataclass(frozen=True)
class Reconciliation:
    reconciled: bool
    diff: str | None
    internal_qty: Decimal
    venue_qty: Decimal | None
    details: dict[str, Any]


def reconcile(
    state: AccountState,
    venue: VenueAccount,
    instrument_id: str,
    journal_open_cids: set[str],
    *,
    qty_tolerance: Decimal = ZERO,
    cash_tolerance: Decimal = Decimal("0.000001"),
) -> Reconciliation:
    problems: list[str] = []
    vq = venue.positions.get(instrument_id, ZERO)
    if abs(vq - state.position) > qty_tolerance:
        problems.append(f"position internal {state.position} != venue {vq}")
    for other, q in venue.positions.items():
        if other != instrument_id and q != 0:
            problems.append(f"unexpected venue position {other} {q}")
    if venue.cash_quote is not None and abs(venue.cash_quote - state.cash) > cash_tolerance:
        problems.append(f"cash internal {state.cash} != venue {venue.cash_quote}")
    missing = sorted(journal_open_cids - venue.open_client_order_ids)
    extra = sorted(venue.open_client_order_ids - journal_open_cids)
    if missing:
        problems.append(f"orders open in journal but not at venue: {missing}")
    if extra:
        problems.append(f"orders open at venue but not in journal: {extra}")
    return Reconciliation(
        not problems,
        "; ".join(problems) or None,
        state.position,
        vq,
        {
            "internal_qty": str(state.position),
            "venue_qty": str(vq),
            "internal_cash": str(state.cash),
            "venue_cash": None if venue.cash_quote is None else str(venue.cash_quote),
        },
    )


def position_snapshot(  # noqa: PLR0917
    session: Session,
    state: AccountState,
    rec: Reconciliation,
    mark: Decimal,
    as_of: datetime,
    sources: list[dict[str, Any]],
) -> PositionSnapshot:
    entry = state.portfolio.open_trade_entry_price
    return from_payload(
        PositionSnapshot,
        {
            "schema_version": "1.0.0",
            "snapshot_id": deterministic_id("pos", session.session_id, to_iso_z(as_of)),
            "mode": session.mode,
            "instrument": session.config["instrument"],
            "strategy": {
                "strategy_id": session.strategy_id,
                "strategy_version": session.strategy_version,
            },
            "quantity": decimal_str(state.position),
            "avg_entry_price": None if entry is None else decimal_str(entry),
            "mark_price": decimal_str(mark),
            "unrealized_pnl_quote": float(state.portfolio.unrealized_pnl(mark)),
            "realized_pnl_quote": float(state.realized_pnl),
            "funding_paid_quote": float(state.portfolio.funding_paid),
            "as_of": to_iso_z(as_of),
            "reconciled": rec.reconciled,
            "reconciliation_diff": rec.diff,
            "provenance": journal.prov(sources, at=as_of),
        },
    )


def trade_outcome(session: Session, t: TradeRecord, sources: list[dict[str, Any]]) -> TradeOutcome:
    return from_payload(
        TradeOutcome,
        {
            "schema_version": "1.0.0",
            "outcome_id": deterministic_id(
                "to", session.session_id, to_iso_z(t.entry_time), t.order_ids[0]
            ),
            "strategy": {
                "strategy_id": session.strategy_id,
                "strategy_version": session.strategy_version,
            },
            "mode": session.mode,
            "instrument": session.config["instrument"],
            "direction": t.direction,
            "entry_time": to_iso_z(t.entry_time),
            "exit_time": to_iso_z(t.exit_time),
            "entry_price": decimal_str(t.entry_price),
            "exit_price": decimal_str(t.exit_price),
            "quantity": decimal_str(t.quantity),
            "gross_pnl_quote": float(t.gross_pnl),
            "fees_quote": float(t.fees),
            "slippage_quote": float(t.slippage),
            "funding_quote": float(t.funding),
            "net_pnl_quote": float(t.net_pnl),
            "return_pct": t.return_pct,
            "holding_bars": max(0, t.holding_bars),
            "regime_label_at_entry": t.meta.get("regime_label"),
            "exit_reason": t.exit_reason,
            "signal_ids": list(t.signal_ids),
            "order_ids": list(t.order_ids),
            "provenance": journal.prov(
                [
                    *sources,
                    {"kind": "other", "ref": f"execution_session:{session.session_id}"},
                ],
                at=t.exit_time,
            ),
        },
    )


def position_view(
    state: AccountState,
    k: int,
    mark: Decimal,
    index_of_open: Callable[[datetime], int | None],
    index_of_close: Callable[[datetime], int | None],
) -> PositionView:
    """:class:`PositionView` at bar ``k`` - the backtest tracker's definition: ``bars_held``
    counts bar closes since the entry fill bar (inclusive), ``bars_since_exit`` bar closes since
    the bar of the last exit fill."""
    pos = state.position
    side = 1 if pos > 0 else (-1 if pos < 0 else 0)
    entry_time = state.portfolio.open_trade_entry_time
    bars_held = 0
    if side != 0 and entry_time is not None:
        ek = index_of_open(entry_time)  # entries are market fills at a bar open
        bars_held = 0 if ek is None else k - ek + 1
    bars_since_exit = None
    last_reason = None
    if state.trades:
        last = state.trades[-1]
        intrabar = last.exit_reason in ("stop_loss", "take_profit")  # stamped at bar close
        xk = index_of_close(last.exit_time) if intrabar else index_of_open(last.exit_time)
        bars_since_exit = None if xk is None else k - xk
        last_reason = last.exit_reason
    equity = state.equity(mark)
    entry = state.portfolio.open_trade_entry_price
    return PositionView(
        side=side,
        bars_held=bars_held,
        entry_price=None if entry is None else float(entry),
        bars_since_exit=bars_since_exit,
        last_exit_reason=last_reason,
        exposure=float(pos * mark / equity) if equity > 0 else 0.0,
    )

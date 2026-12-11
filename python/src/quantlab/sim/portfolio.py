"""Single-instrument portfolio accounting (exact ``Decimal``) and round-trip trade records.

Cash-flow formulation, valid for spot and linear (USDT-margined) perpetuals:

* buy ``q`` at ``p``: ``cash -= q*p + fee``; sell: ``cash += q*p - fee``
* funding: ``cash -= position * price * rate`` (see :mod:`quantlab.sim.costs`)
* ``equity = cash + position * mark``  (identity holds at every step; tested)

Per round trip (flat -> position -> flat):

* ``net_pnl  = direction * (exit_notional - entry_notional) - fees - funding``
* ``slippage = sum(|fill - reference| * qty)`` (already inside the fill prices)
* ``gross_pnl = net_pnl + fees + slippage + funding`` = PnL at reference prices before costs.

So ``sum(net_pnl of closed trades) + unrealized = equity - initial cash`` (tested).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from quantlab.sim.costs import CostModel
from quantlab.sim.fills import Fill
from quantlab.sim.instrument import ZERO

EXIT_REASON_BY_PURPOSE = {"stop_loss": "stop_loss", "take_profit": "take_profit"}
# Smallest booked amount (quote currency). A fill split across two trades (a reversal) shares its
# fee pro rata: the closing share is rounded to this quantum and the opening part takes the exact
# remainder, so the parts sum to the fill's fee; slippage is split the same way, its closing share
# being |price - reference| * qty exactly. Funding payments are rounded to it too. Unrounded, such
# figures (a 1/3 fee share, a 1e-38 funding rate) carry more digits than the 28-digit Decimal
# context adds exactly and broke gross == net + fees + slippage + funding by ~1e-29.
ACCOUNTING_QUANTUM = Decimal("1e-18")
_QUANTUM_EXP = -18


def _book(amount: Decimal) -> Decimal:
    """``amount`` rounded to :data:`ACCOUNTING_QUANTUM` (only touches finer amounts, so a large
    value never overflows the context's precision)."""
    exp = amount.as_tuple().exponent
    if isinstance(exp, int) and exp < _QUANTUM_EXP:
        return amount.quantize(ACCOUNTING_QUANTUM)
    return amount


@dataclass(frozen=True)
class TradeRecord:
    trade_id: str
    direction: str  # 'long' | 'short'
    entry_time: datetime
    exit_time: datetime
    entry_price: Decimal  # average fill price incl. slippage
    exit_price: Decimal
    quantity: Decimal  # base units (max absolute position of the round trip)
    entry_notional: Decimal
    gross_pnl: Decimal
    fees: Decimal
    slippage: Decimal
    funding: Decimal  # paid (> 0) or received (< 0)
    net_pnl: Decimal
    holding_bars: int
    exit_reason: str
    signal_ids: tuple[str, ...]
    order_ids: tuple[str, ...]
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def return_pct(self) -> float:
        """Net PnL relative to entry notional, in percent (5.0 = 5 %)."""
        return float(self.net_pnl / self.entry_notional * 100) if self.entry_notional else 0.0


@dataclass
class _OpenTrade:
    direction: int
    entry_time: datetime
    entry_qty: Decimal = ZERO
    entry_notional: Decimal = ZERO
    entry_ref_notional: Decimal = ZERO
    exit_qty: Decimal = ZERO
    exit_notional: Decimal = ZERO
    exit_ref_notional: Decimal = ZERO
    max_qty: Decimal = ZERO
    fees: Decimal = ZERO
    slippage: Decimal = ZERO
    funding: Decimal = ZERO
    signal_ids: list[str] = field(default_factory=list)
    order_ids: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


class Portfolio:
    def __init__(self, initial_cash: Decimal, costs: CostModel) -> None:
        if initial_cash <= 0:
            raise ValueError("initial cash must be > 0")
        self.initial_cash = initial_cash
        self.costs = costs
        self.cash = initial_cash
        self.position = ZERO
        self.fees_paid = ZERO
        self.slippage_paid = ZERO
        self.funding_paid = ZERO
        self.traded_notional = ZERO
        self.trades: list[TradeRecord] = []
        self._open: _OpenTrade | None = None
        self._trade_seq = 0

    # ---- queries ----------------------------------------------------------------------
    def equity(self, mark: Decimal) -> Decimal:
        return self.cash + self.position * mark

    def unrealized_pnl(self, mark: Decimal) -> Decimal:
        """Net PnL of the open trade so far if it were closed at ``mark`` without costs."""
        t = self._open
        if t is None:
            return ZERO
        open_qty = t.entry_qty - t.exit_qty
        value_now = t.exit_notional + open_qty * mark
        return t.direction * (value_now - t.entry_notional) - t.fees - t.funding

    @property
    def open_trade_meta(self) -> dict[str, Any] | None:
        return None if self._open is None else self._open.meta

    @property
    def open_trade_entry_time(self) -> datetime | None:
        return None if self._open is None else self._open.entry_time

    @property
    def open_trade_entry_price(self) -> Decimal | None:
        t = self._open
        return None if t is None or not t.entry_qty else t.entry_notional / t.entry_qty

    # ---- mutations --------------------------------------------------------------------
    def apply_funding(self, price: Decimal, rate: Decimal) -> Decimal:
        payment = _book(self.costs.funding_payment(self.position, price, rate))
        if payment:
            self.cash -= payment
            self.funding_paid += payment
            if self._open is not None:
                self._open.funding += payment
        return payment

    def apply_fill(
        self, fill: Fill, bar_seconds: float, meta: dict[str, Any] | None = None
    ) -> list[TradeRecord]:
        """Book a fill; returns trades closed by it (a reversal closes one and opens another)."""
        self.cash -= fill.signed_qty * fill.price + fill.fee
        self.fees_paid += fill.fee
        self.slippage_paid += fill.slippage_cost
        self.traded_notional += fill.notional
        closed: list[TradeRecord] = []
        remaining = fill.qty
        fee_left, slip_left = fill.fee, fill.slippage_cost

        def costs(qty: Decimal) -> tuple[Decimal, Decimal]:
            nonlocal fee_left, slip_left
            if qty == remaining:  # last part of the fill: the exact remainder
                fee, slip = fee_left, slip_left
            else:
                fee = _book(fill.fee * qty / fill.qty)
                slip = abs(fill.price - fill.reference_price) * qty  # == slippage_cost pro rata
            fee_left -= fee
            slip_left -= slip
            return fee, slip

        while remaining > 0:
            direction = 1 if fill.side == "buy" else -1
            if self.position == 0:
                self._open = _OpenTrade(direction, fill.time, meta=dict(meta or {}))
                self._book_part(fill, remaining, *costs(remaining), is_entry=True)
                self.position += direction * remaining
                remaining = ZERO
            elif (self.position > 0) == (direction > 0):
                self._book_part(fill, remaining, *costs(remaining), is_entry=True)
                self.position += direction * remaining
                remaining = ZERO
            else:
                part = min(remaining, abs(self.position))
                self._book_part(fill, part, *costs(part), is_entry=False)
                self.position += direction * part
                remaining -= part
                if self.position == 0:
                    closed.append(self._close(fill, bar_seconds))
        return closed

    def _book_part(
        self, fill: Fill, qty: Decimal, fee: Decimal, slippage: Decimal, *, is_entry: bool
    ) -> None:
        t = self._open
        assert t is not None
        if is_entry:
            t.entry_qty += qty
            t.entry_notional += qty * fill.price
            t.entry_ref_notional += qty * fill.reference_price
            t.max_qty = max(t.max_qty, t.entry_qty - t.exit_qty)
        else:
            t.exit_qty += qty
            t.exit_notional += qty * fill.price
            t.exit_ref_notional += qty * fill.reference_price
        t.fees += fee
        t.slippage += slippage
        if fill.signal_id and fill.signal_id not in t.signal_ids:
            t.signal_ids.append(fill.signal_id)
        if fill.order_id not in t.order_ids:
            t.order_ids.append(fill.order_id)

    def _close(self, fill: Fill, bar_seconds: float) -> TradeRecord:
        t = self._open
        assert t is not None
        self._open = None
        self._trade_seq += 1
        d = t.direction
        net = d * (t.exit_notional - t.entry_notional) - t.fees - t.funding
        gross = d * (t.exit_ref_notional - t.entry_ref_notional)
        held = (fill.time - t.entry_time).total_seconds() / bar_seconds if bar_seconds else 0.0
        reason = EXIT_REASON_BY_PURPOSE.get(fill.purpose, fill.reason)
        return self._record(t, fill.time, net, gross, round(held), reason)

    def _record(  # noqa: PLR0917
        self,
        t: _OpenTrade,
        exit_time: datetime,
        net: Decimal,
        gross: Decimal,
        holding: int,
        reason: str,
    ) -> TradeRecord:
        rec = TradeRecord(
            trade_id=f"T{self._trade_seq:06d}",
            direction="long" if t.direction > 0 else "short",
            entry_time=t.entry_time,
            exit_time=exit_time,
            entry_price=t.entry_notional / t.entry_qty,
            exit_price=t.exit_notional / t.exit_qty,
            quantity=t.max_qty,
            entry_notional=t.entry_notional,
            gross_pnl=gross,
            fees=t.fees,
            slippage=t.slippage,
            funding=t.funding,
            net_pnl=net,
            holding_bars=holding,
            exit_reason=reason,
            signal_ids=tuple(t.signal_ids),
            order_ids=tuple(t.order_ids),
            meta=t.meta,
        )
        self.trades.append(rec)
        return rec

"""Event-driven, bar-by-bar execution simulator (shared by backtests, validation and paper mode).

Per processed bar, in this order (``process_bar``):

1. **Funding** events due at or before the bar's ``open_time`` are charged on the position held
   across that instant at the bar's open price (perpetuals with ``include_funding`` only).
2. **Market** orders submitted before this bar fill at its open +/- slippage (taker), in
   submission order. Reduce-only orders are capped at the open position (cancelled if flat).
3. Other working **limit / stop** orders are evaluated against the bar (``fills`` rules).
4. **Protective orders** (stop-loss / take-profit attached to the position) are evaluated with
   worst-case ordering: if both could fill, the stop fills and the take-profit is cancelled.
   Brackets of an entry filled at this bar's open are live for the rest of the bar.
5. The position is **marked** at the bar close and an :class:`EquityPoint` is recorded.

Decisions are made by the caller *after* ``process_bar`` returns (bar closed), and the orders
it submits can only fill from the next bar on - next-bar execution is structural.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from quantlab.sim.costs import CostModel, MarketContext, Side
from quantlab.sim.fills import (
    Bar,
    Fill,
    Order,
    limit_reference,
    stop_and_target_resolution,
    stop_reference,
)
from quantlab.sim.instrument import InstrumentSpec
from quantlab.sim.portfolio import Portfolio, TradeRecord


class SimulationError(RuntimeError):
    pass


@dataclass(frozen=True)
class FundingEvent:
    time: datetime  # funding timestamp (nominal)
    rate: Decimal  # fraction per funding interval; longs pay when > 0


class FundingSchedule:
    """Sorted funding events consumed as bars advance (each event applied at most once)."""

    def __init__(self, events: Iterable[FundingEvent]) -> None:
        self._events = sorted(events, key=lambda e: e.time)
        self._i = 0

    def due(self, until: datetime) -> list[FundingEvent]:
        out: list[FundingEvent] = []
        while self._i < len(self._events) and self._events[self._i].time <= until:
            out.append(self._events[self._i])
            self._i += 1
        return out

    def skip_until(self, t: datetime) -> None:
        """Discard events strictly before ``t`` (e.g. before the first simulated bar)."""
        while self._i < len(self._events) and self._events[self._i].time < t:
            self._i += 1


@dataclass(frozen=True)
class EquityPoint:
    open_time: datetime
    close_time: datetime
    close: Decimal
    equity: Decimal
    cash: Decimal
    position: Decimal
    in_market: bool  # position held at any point of the bar
    fees_cum: Decimal
    slippage_cum: Decimal
    funding_cum: Decimal


@dataclass
class SimStats:
    slippage_fallbacks: int = 0
    rejected_orders: list[str] = field(default_factory=list)


class Simulator:
    def __init__(
        self,
        spec: InstrumentSpec,
        costs: CostModel,
        initial_cash: Decimal,
        *,
        order_id_prefix: str = "O",
    ) -> None:
        self.spec = spec
        self.costs = costs
        self.portfolio = Portfolio(initial_cash, costs)
        self.orders: list[Order] = []
        self.fills: list[Fill] = []
        self.equity_curve: list[EquityPoint] = []
        self.stats = SimStats()
        self.last_bar: Bar | None = None
        self._seq = 0
        self._prefix = order_id_prefix

    # ---- orders -----------------------------------------------------------------------
    def next_order_id(self) -> str:
        self._seq += 1
        return f"{self._prefix}{self._seq:07d}"

    def submit(self, order: Order) -> Order:
        if (
            order.side == "sell"
            and not order.reduce_only
            and not self.spec.shortable
            and self.portfolio.position - order.qty < 0
        ):
            raise SimulationError(f"{self.spec.instrument_id} cannot be sold short")
        self.orders.append(order)
        return order

    def cancel(self, order_id: str) -> None:
        self.orders = [o for o in self.orders if o.order_id != order_id]

    def cancel_protective(self) -> None:
        self.orders = [o for o in self.orders if o.purpose not in ("stop_loss", "take_profit")]

    @property
    def position(self) -> Decimal:
        return self.portfolio.position

    def protective_orders(self) -> list[Order]:
        return [o for o in self.orders if o.purpose in ("stop_loss", "take_profit")]

    def equity(self, mark: Decimal | None = None) -> Decimal:
        if mark is None:
            if self.last_bar is None:
                return self.portfolio.cash
            mark = self.last_bar.close
        return self.portfolio.equity(mark)

    # ---- bar processing ---------------------------------------------------------------
    def process_bar(
        self,
        bar: Bar,
        ctx: MarketContext | None = None,
        funding: Sequence[FundingEvent] = (),
    ) -> list[Fill]:
        """Advance one closed bar. ``ctx`` = decision-time inputs (previous closed bar) for
        slippage. Returns the fills that happened in this bar."""
        if self.last_bar is not None and bar.open_time < self.last_bar.close_time:
            raise SimulationError(f"bar {bar.open_time} overlaps or precedes previous bar")
        bar_seconds = (bar.close_time - bar.open_time).total_seconds()
        start_position = self.portfolio.position
        if self.spec.is_perpetual:
            for ev in funding:
                self.portfolio.apply_funding(bar.open, ev.rate)
        new_fills: list[Fill] = []
        # 2. market orders at the open
        for order in [o for o in self.orders if o.order_type == "market"]:
            self._remove(order)
            fill = self._execute(order, bar.open, "taker", bar.open_time, ctx)
            if fill is not None:
                new_fills.append(fill)
                self._book(fill, order, bar, bar_seconds, intrabar=False)
        # 3. non-protective limit / stop orders
        for order in [
            o
            for o in self.orders
            if o.order_type != "market" and o.purpose not in ("stop_loss", "take_profit")
        ]:
            hit = self._trigger(order, bar)
            order.bars_seen += 1
            if hit is None:
                continue
            ref, liq = hit
            self._remove(order)
            fill = self._execute(order, ref, liq, bar.close_time, ctx)
            if fill is not None:
                new_fills.append(fill)
                self._book(fill, order, bar, bar_seconds, intrabar=True)
        # 4. protective orders, worst case
        prot = self._protective(bar, ctx)
        if prot is not None:
            pfill, porder = prot
            new_fills.append(pfill)
            self._book(pfill, porder, bar, bar_seconds, intrabar=True)
        if self.portfolio.position == 0:
            self.orders = [o for o in self.orders if not o.reduce_only]
        self.last_bar = bar
        self._mark(
            bar, in_market=start_position != 0 or self.portfolio.position != 0 or bool(new_fills)
        )
        self.fills.extend(new_fills)
        return new_fills

    def liquidate_at_close(
        self, reason: str = "end_of_data", ctx: MarketContext | None = None
    ) -> Fill | None:
        """Close any open position at the last bar's close (taker, slippage) and re-mark."""
        bar = self.last_bar
        if bar is None or self.portfolio.position == 0:
            return None
        pos = self.portfolio.position
        order = Order(
            order_id=self.next_order_id(),
            side="sell" if pos > 0 else "buy",
            qty=abs(pos),
            order_type="market",
            purpose="exit",
            submitted_at=bar.close_time,
            reduce_only=True,
            reason=reason,
        )
        self.orders = [o for o in self.orders if not o.reduce_only]
        fill = self._execute(order, bar.close, "taker", bar.close_time, ctx)
        if fill is None:
            return None
        self.portfolio.apply_fill(fill, (bar.close_time - bar.open_time).total_seconds())
        self.fills.append(fill)
        self.equity_curve.pop()
        self._mark(bar, in_market=True)
        return fill

    # ---- internals --------------------------------------------------------------------
    def _remove(self, order: Order) -> None:
        self.orders = [o for o in self.orders if o is not order]

    def _trigger(self, order: Order, bar: Bar) -> tuple[Decimal, str] | None:
        if order.order_type == "stop_market":
            assert order.stop_price is not None
            ref = stop_reference(order.side, order.stop_price, bar)
            return None if ref is None else (ref, "taker")
        assert order.limit_price is not None
        res = limit_reference(order.side, order.limit_price, bar, is_new=order.bars_seen == 0)
        return None if res is None else (res[0], res[1])

    def _protective(self, bar: Bar, ctx: MarketContext | None) -> tuple[Fill, Order] | None:
        prot = [
            o
            for o in self.protective_orders()
            if not (
                o.tags.get("eligible_from") and bar.open_time.isoformat() < o.tags["eligible_from"]
            )
        ]
        if not prot or self.portfolio.position == 0:
            return None
        stop = next((o for o in prot if o.purpose == "stop_loss"), None)
        target = next((o for o in prot if o.purpose == "take_profit"), None)
        stop_ref = None
        if stop is not None:
            assert stop.stop_price is not None
            stop_ref = stop_reference(stop.side, stop.stop_price, bar)
        target_ref = None
        if target is not None:
            assert target.limit_price is not None
            res = limit_reference(target.side, target.limit_price, bar, is_new=False)
            target_ref = None if res is None else res[0]
        which = stop_and_target_resolution(stop_ref, target_ref)
        if which == "none":
            return None
        self.cancel_protective()
        if which == "stop":
            assert stop is not None and stop_ref is not None
            order, fill = stop, self._execute(stop, stop_ref, "taker", bar.close_time, ctx)
        else:
            assert target is not None and target_ref is not None
            order, fill = target, self._execute(target, target_ref, "maker", bar.close_time, ctx)
        return None if fill is None else (fill, order)

    def _execute(
        self,
        order: Order,
        ref: Decimal,
        liquidity: str,
        time: datetime,
        ctx: MarketContext | None,
    ) -> Fill | None:
        qty = order.qty
        if order.reduce_only:
            pos = self.portfolio.position
            closing = (pos > 0 and order.side == "sell") or (pos < 0 and order.side == "buy")
            if not closing:
                return None
            qty = min(qty, abs(pos))
        qty = self.spec.round_qty(qty)
        if qty <= 0:
            self.stats.rejected_orders.append(f"{order.order_id}: qty rounds to zero")
            return None
        if not order.reduce_only and not self.spec.is_tradeable(qty, ref):
            self.stats.rejected_orders.append(f"{order.order_id}: below exchange minimums")
            return None
        side: Side = order.side
        if liquidity == "taker":
            quote = self.costs.slippage(float(qty * ref), ctx)
            if quote.fallback:
                self.stats.slippage_fallbacks += 1
            price = self.costs.slipped_price(ref, side, quote.bps, self.spec)
            if order.order_type == "limit" and order.limit_price is not None:
                price = (
                    min(price, order.limit_price)
                    if side == "buy"
                    else max(price, order.limit_price)
                )
            bps = quote.bps
        else:
            price, bps = ref, 0.0
        fee = self.costs.fee(qty, price, "taker" if liquidity == "taker" else "maker")
        return Fill(
            order_id=order.order_id,
            time=time,
            side=side,
            qty=qty,
            price=price,
            reference_price=ref,
            liquidity="taker" if liquidity == "taker" else "maker",
            fee=fee,
            slippage_cost=abs(price - ref) * qty,
            slippage_bps=bps,
            purpose=order.purpose,
            reason=order.reason,
            signal_id=order.signal_id,
        )

    def _book(
        self,
        fill: Fill,
        order: Order,
        bar: Bar,
        bar_seconds: float,
        *,
        intrabar: bool,
    ) -> list[TradeRecord]:
        was_flat = self.portfolio.position == 0
        closed = self.portfolio.apply_fill(fill, bar_seconds, order.meta)
        if self.portfolio.position == 0:
            self.cancel_protective()
        elif was_flat or closed:
            self._attach_brackets(fill, order, bar, intrabar=intrabar)
        return closed

    def _attach_brackets(self, fill: Fill, source: Order, bar: Bar, *, intrabar: bool) -> None:
        pos = self.portfolio.position
        exit_side: Side = "sell" if pos > 0 else "buy"
        sign = 1 if pos > 0 else -1
        if source.stop_distance is not None:
            stop_px = self.spec.round_price(fill.price - sign * source.stop_distance)
            if stop_px > 0:
                self.orders.append(
                    Order(
                        order_id=self.next_order_id(),
                        side=exit_side,
                        qty=abs(pos),
                        order_type="stop_market",
                        purpose="stop_loss",
                        submitted_at=fill.time,
                        stop_price=stop_px,
                        reduce_only=True,
                        reason="stop_loss",
                        signal_id=fill.signal_id,
                    )
                )
        if source.take_profit_distance is not None:
            tp_px = self.spec.round_price(fill.price + sign * source.take_profit_distance)
            tags = {"eligible_from": bar.close_time.isoformat()} if intrabar else {}
            self.orders.append(
                Order(
                    order_id=self.next_order_id(),
                    side=exit_side,
                    qty=abs(pos),
                    order_type="limit",
                    purpose="take_profit",
                    submitted_at=fill.time,
                    limit_price=tp_px,
                    reduce_only=True,
                    reason="take_profit",
                    signal_id=fill.signal_id,
                    tags=tags,
                )
            )

    def _mark(self, bar: Bar, *, in_market: bool) -> None:
        p = self.portfolio
        self.equity_curve.append(
            EquityPoint(
                open_time=bar.open_time,
                close_time=bar.close_time,
                close=bar.close,
                equity=p.equity(bar.close),
                cash=p.cash,
                position=p.position,
                in_market=in_market,
                fees_cum=p.fees_paid,
                slippage_cum=p.slippage_paid,
                funding_cum=p.funding_paid,
            )
        )

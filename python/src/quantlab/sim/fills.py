"""Orders, bars, fills and the conservative OHLC fill rules.

Fill rules (pure functions, tested in ``tests/sim/test_fills.py``). A bar is only known through
its open/high/low/close, so the rules assume the least favourable path consistent with it:

* **Market** orders submitted after bar ``t`` closed fill at the **open of the next processed
  bar** ``t+1`` +/- slippage (taker).
* **Stop-market** (sell stop ``S`` / buy stop ``S``): if the bar *opens* beyond the stop (gap)
  the reference price is the **open**; otherwise, if the bar's low (high) reaches ``S`` the
  reference is ``S``. Then slippage is applied (taker).
* **Limit** (buy ``L`` / sell ``L``): a *new* order whose limit is marketable at the open fills
  at the open as taker (slippage applied, capped at ``L``). Otherwise it fills only if price
  **trades through** the limit (``low < L`` for buys, ``high > L`` for sells - touching is not
  enough), at ``L`` as maker with no slippage. A resting limit that is gapped through fills at
  ``L`` (no price improvement assumed).
* **Stop and take-profit both touched in one bar**: the stop is assumed to have filled first
  (worst case); the take-profit is cancelled.
* Fills of market orders are stamped at the bar's ``open_time``; intrabar (stop/limit) fills at
  the bar's ``close_time`` (the earliest time the fill is known to have happened).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from quantlab.sim.costs import Liquidity, Side

OrderType = Literal["market", "limit", "stop_market"]
Purpose = Literal["entry", "exit", "stop_loss", "take_profit"]


@dataclass(frozen=True)
class Bar:
    open_time: datetime
    close_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal

    def __post_init__(self) -> None:
        if not (self.low <= min(self.open, self.close) and self.high >= max(self.open, self.close)):
            raise ValueError(f"inconsistent OHLC bar at {self.open_time}")


@dataclass
class Order:
    """An order working in the simulator. ``qty`` is positive; ``side`` gives direction.

    ``stop_distance`` / ``take_profit_distance`` (entry orders only) attach protective orders
    when the entry fills: stop at ``fill -/+ stop_distance``, take-profit at
    ``fill +/- take_profit_distance`` (tick-rounded), both reduce-only, one-cancels-other.
    """

    order_id: str
    side: Side
    qty: Decimal
    order_type: OrderType
    purpose: Purpose
    submitted_at: datetime
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    reduce_only: bool = False
    reason: str = "signal"
    signal_id: str | None = None
    stop_distance: Decimal | None = None
    take_profit_distance: Decimal | None = None
    tags: dict[str, str] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)  # copied onto the trade it opens
    bars_seen: int = 0  # bars this order has been evaluated against (0 = new)

    def __post_init__(self) -> None:
        if self.qty <= 0:
            raise ValueError("order qty must be > 0")
        if self.order_type == "limit" and self.limit_price is None:
            raise ValueError("limit order needs limit_price")
        if self.order_type == "stop_market" and self.stop_price is None:
            raise ValueError("stop order needs stop_price")


@dataclass(frozen=True)
class Fill:
    order_id: str
    time: datetime
    side: Side
    qty: Decimal  # positive
    price: Decimal  # executed price incl. slippage
    reference_price: Decimal  # price before slippage
    liquidity: Liquidity
    fee: Decimal
    slippage_cost: Decimal  # |price - reference| * qty
    slippage_bps: float
    purpose: Purpose
    reason: str
    signal_id: str | None

    @property
    def signed_qty(self) -> Decimal:
        return self.qty if self.side == "buy" else -self.qty

    @property
    def notional(self) -> Decimal:
        return self.qty * self.price


def stop_reference(side: Side, stop: Decimal, bar: Bar) -> Decimal | None:
    """Reference price of a stop-market order in ``bar`` (gap -> open), or None if untouched."""
    if side == "sell":
        if bar.open <= stop:
            return bar.open
        return stop if bar.low <= stop else None
    if bar.open >= stop:
        return bar.open
    return stop if bar.high >= stop else None


def limit_reference(
    side: Side, limit: Decimal, bar: Bar, is_new: bool
) -> tuple[Decimal, Liquidity] | None:
    """(reference price, liquidity) of a limit order in ``bar`` or None if not filled."""
    if side == "buy":
        if is_new and bar.open <= limit:
            return bar.open, "taker"
        return (limit, "maker") if bar.low < limit else None
    if is_new and bar.open >= limit:
        return bar.open, "taker"
    return (limit, "maker") if bar.high > limit else None


def stop_and_target_resolution(
    stop_ref: Decimal | None, target_ref: Decimal | None
) -> Literal["stop", "target", "none"]:
    """Worst-case ordering when both protective orders could have filled in the same bar."""
    if stop_ref is not None:
        return "stop"
    if target_ref is not None:
        return "target"
    return "none"

"""Hand-made SYNTHETIC bars for simulator unit tests (not market data)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from quantlab.sim import Bar, CostModel, InstrumentSpec, Order

T0 = datetime(2024, 1, 1, tzinfo=UTC)
H = timedelta(hours=1)
D = Decimal

# Fine-grained instrument so arithmetic in tests is not disturbed by rounding.
FINE = InstrumentSpec(
    instrument_id="binance:usdm_perp:BTCUSDT",
    tick_size=D("0.0001"),
    lot_size=D("0.0001"),
    min_qty=D("0.0001"),
    min_notional=D("0"),
    is_perpetual=True,
    shortable=True,
)
NO_COSTS = CostModel(0.0, 0.0, "fixed_bps", 0.0, True)


def bar(i: int, o: float, h: float, low: float, c: float) -> Bar:
    t = T0 + i * H
    return Bar(t, t + H, D(str(o)), D(str(h)), D(str(low)), D(str(c)))


def market(
    oid: str,
    side: str,
    qty: str,
    *,
    purpose: str = "entry",
    stop: str | None = None,
    tp: str | None = None,
    reduce_only: bool = False,
    reason: str = "signal",
) -> Order:
    return Order(
        order_id=oid,
        side=side,  # type: ignore[arg-type]
        qty=D(qty),
        order_type="market",
        purpose=purpose,  # type: ignore[arg-type]
        submitted_at=T0,
        reduce_only=reduce_only,
        reason=reason,
        stop_distance=None if stop is None else D(stop),
        take_profit_distance=None if tp is None else D(tp),
    )

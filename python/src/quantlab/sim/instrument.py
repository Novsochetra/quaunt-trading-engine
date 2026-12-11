"""Exchange instrument trading rules (tick size, lot size, minimums) and Decimal rounding.

Quantities and prices that cross the simulation boundary are :class:`~decimal.Decimal`.

Default specs:

* ``BTCUSDT_SPOT`` - Binance Spot filters retrieved 2026-12-11 10:33 UTC from
  ``https://data-api.binance.vision/api/v3/exchangeInfo?symbol=BTCUSDT``: PRICE_FILTER
  tickSize 0.01, LOT_SIZE stepSize 0.00001 / minQty 0.00001, NOTIONAL minNotional 5.
* ``BTCUSDT_PERP`` - Binance USD-M filters **assumed** (tickSize 0.10, stepSize 0.001,
  minQty 0.001, MIN_NOTIONAL 100): the futures API (``fapi``) is geo-blocked from this
  environment (ADR 0005) so they could not be verified programmatically. Override with an
  explicit :class:`InstrumentSpec` when the real values are known.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal

ZERO = Decimal(0)


def to_decimal(x: float | int | str | Decimal) -> Decimal:
    """Exact-as-printed conversion (``repr`` of a float, never its binary expansion)."""
    if isinstance(x, Decimal):
        return x
    if isinstance(x, float):
        return Decimal(repr(float(x)))
    return Decimal(x)


def decimal_str(x: Decimal) -> str:
    """Plain (non-exponent) decimal string for ``DecimalString`` contract fields."""
    s = format(x.normalize(), "f")
    return "0" if s in {"-0", ""} else s


@dataclass(frozen=True)
class InstrumentSpec:
    instrument_id: str  # 'binance:usdm_perp:BTCUSDT'
    tick_size: Decimal
    lot_size: Decimal
    min_qty: Decimal
    min_notional: Decimal
    is_perpetual: bool
    shortable: bool

    def round_price(self, price: Decimal, mode: str = "nearest") -> Decimal:
        """Round to the tick grid: ``nearest`` (half-even), ``up`` or ``down``."""
        rounding = {"nearest": ROUND_HALF_EVEN, "up": ROUND_CEILING, "down": ROUND_FLOOR}[mode]
        return (price / self.tick_size).to_integral_value(rounding=rounding) * self.tick_size

    def round_qty(self, qty: Decimal) -> Decimal:
        """Round a quantity toward zero to the lot grid (never trade more than intended)."""
        return (qty / self.lot_size).to_integral_value(rounding=ROUND_DOWN) * self.lot_size

    def is_tradeable(self, qty: Decimal, price: Decimal) -> bool:
        qty = abs(qty)
        return qty >= self.min_qty and qty * price >= self.min_notional


BTCUSDT_SPOT = InstrumentSpec(
    instrument_id="binance:spot:BTCUSDT",
    tick_size=Decimal("0.01"),
    lot_size=Decimal("0.00001"),
    min_qty=Decimal("0.00001"),
    min_notional=Decimal("5"),
    is_perpetual=False,
    shortable=False,
)
BTCUSDT_PERP = InstrumentSpec(
    instrument_id="binance:usdm_perp:BTCUSDT",
    tick_size=Decimal("0.10"),
    lot_size=Decimal("0.001"),
    min_qty=Decimal("0.001"),
    min_notional=Decimal("100"),
    is_perpetual=True,
    shortable=True,
)

DEFAULT_SPECS: dict[str, InstrumentSpec] = {
    BTCUSDT_SPOT.instrument_id: BTCUSDT_SPOT,
    BTCUSDT_PERP.instrument_id: BTCUSDT_PERP,
}


def instrument_spec(instrument_id: str) -> InstrumentSpec:
    try:
        return DEFAULT_SPECS[instrument_id]
    except KeyError:
        raise KeyError(f"no InstrumentSpec for {instrument_id}; pass one explicitly") from None

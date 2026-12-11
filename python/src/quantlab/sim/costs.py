"""Transaction cost model built from the ``CostAssumptions`` contract.

Conventions (all tested in ``tests/sim/test_costs.py``):

**Fees** - ``fee = |qty| * fill_price * fee_bps / 10_000``; taker fee for market, stop and
marketable limit orders, maker fee for resting limit orders that are traded through. A negative
maker fee (rebate) is allowed by the contract and yields a negative fee.

**Slippage** - per-side, in bps of the *reference price* (bar open for market orders, trigger
price or gap open for stops). Fill price = ``ref * (1 + s)`` for buys and ``ref * (1 - s)`` for
sells, then rounded to the tick grid *against* the trader. Slippage cost
``= |fill - ref| * |qty|`` is reported separately (it is already inside the fill price, never
charged twice). Models (``s`` in bps; all inputs are known at decision time - the last
*closed* bar before the fill):

* ``fixed_bps``: ``s = slippage_bps``.
* ``volatility_scaled``: ``s = slippage_bps + vol_coeff * atr_bps`` where ``atr_bps`` is
  ATR(14)/close of the last closed bar in bps. ``vol_coeff`` default 0.02 (2 % of one ATR) is
  an uncalibrated assumption, recorded with every run.
* ``spread_plus_impact``: ``s = slippage_bps + impact_coeff * atr_bps * sqrt(notional /
  bar_quote_volume)`` - ``slippage_bps`` plays the half-spread, the second term is the
  square-root impact law with per-bar volatility as sigma and the last closed bar's quote volume
  as the volume scale. ``impact_coeff`` default 1.0 (the conventional order-one constant of
  the square-root law, not calibrated to Binance).

If the volatility / volume input is unavailable (warm-up, gaps) the model falls back to
``slippage_bps`` and counts the fallback (``SlippageQuote.fallback``) - never silently.

**Funding** (USD-M perpetuals only, ``include_funding``) - at every funding timestamp the
holder of a signed position ``q`` (base units, long > 0) pays ``q * price * rate`` quote, i.e.
longs pay shorts when ``rate > 0`` and receive when ``rate < 0``. ``price`` is the price at the
funding instant; the simulator uses the open of the bar starting at that instant (Binance uses
the mark price - the difference is the perp's mark/last spread, typically < 1 bp).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any, Literal

from quantlab.sim.instrument import InstrumentSpec, to_decimal

SlippageModel = Literal["fixed_bps", "volatility_scaled", "spread_plus_impact"]
Liquidity = Literal["taker", "maker"]
Side = Literal["buy", "sell"]
BPS = Decimal(10_000)


@dataclass(frozen=True)
class SlippageParams:
    vol_coeff: float = 0.02
    impact_coeff: float = 1.0


@dataclass(frozen=True)
class MarketContext:
    """Decision-time inputs for slippage (from the last closed bar before the fill)."""

    atr_pct: float | None = None  # ATR / close as a fraction
    quote_volume: float | None = None  # quote volume of that bar


@dataclass(frozen=True)
class SlippageQuote:
    bps: float
    fallback: bool


@dataclass(frozen=True)
class CostModel:
    taker_fee_bps: float
    maker_fee_bps: float
    slippage_model: SlippageModel
    slippage_bps: float
    include_funding: bool
    params: SlippageParams = field(default_factory=SlippageParams)
    notes: str | None = None

    def __post_init__(self) -> None:
        if self.taker_fee_bps < 0 or self.slippage_bps < 0:
            raise ValueError("taker fee and slippage must be >= 0")
        if self.slippage_model not in ("fixed_bps", "volatility_scaled", "spread_plus_impact"):
            raise ValueError(f"unknown slippage model {self.slippage_model}")

    @classmethod
    def from_assumptions(
        cls, assumptions: Mapping[str, Any] | Any, params: SlippageParams | None = None
    ) -> CostModel:
        """From a ``CostAssumptions`` payload dict or generated model."""
        d: Mapping[str, Any] = (
            assumptions if isinstance(assumptions, Mapping) else assumptions.model_dump(mode="json")
        )
        return cls(
            taker_fee_bps=float(d["taker_fee_bps"]),
            maker_fee_bps=float(d["maker_fee_bps"]),
            slippage_model=d["slippage_model"],
            slippage_bps=float(d["slippage_bps"]),
            include_funding=bool(d["include_funding"]),
            params=params or SlippageParams(),
            notes=d.get("notes"),
        )

    def assumptions(self) -> dict[str, Any]:
        """``CostAssumptions`` payload (the slippage params are recorded in ``notes``)."""
        extra = f"slippage params {asdict(self.params)}"
        notes = f"{self.notes}; {extra}" if self.notes and extra not in self.notes else self.notes
        return {
            "taker_fee_bps": self.taker_fee_bps,
            "maker_fee_bps": self.maker_fee_bps,
            "slippage_model": self.slippage_model,
            "slippage_bps": self.slippage_bps,
            "include_funding": self.include_funding,
            "notes": notes or extra,
        }

    def config(self) -> dict[str, Any]:
        """Full, reproducible description (assumptions + model parameters)."""
        return {**self.assumptions(), "slippage_params": asdict(self.params)}

    # ---- fees -------------------------------------------------------------------------
    def fee_bps(self, liquidity: Liquidity) -> float:
        return self.taker_fee_bps if liquidity == "taker" else self.maker_fee_bps

    def fee(self, qty: Decimal, price: Decimal, liquidity: Liquidity) -> Decimal:
        return abs(qty) * price * to_decimal(self.fee_bps(liquidity)) / BPS

    # ---- slippage ---------------------------------------------------------------------
    def slippage(self, notional: float, ctx: MarketContext | None) -> SlippageQuote:
        base = self.slippage_bps
        if self.slippage_model == "fixed_bps":
            return SlippageQuote(base, False)
        atr = ctx.atr_pct if ctx is not None else None
        if atr is None or not math.isfinite(atr) or atr < 0:
            return SlippageQuote(base, True)
        atr_bps = atr * 10_000
        if self.slippage_model == "volatility_scaled":
            return SlippageQuote(base + self.params.vol_coeff * atr_bps, False)
        vol = ctx.quote_volume if ctx is not None else None
        if vol is None or not math.isfinite(vol) or vol <= 0:
            return SlippageQuote(base, True)
        participation = abs(notional) / vol
        return SlippageQuote(
            base + self.params.impact_coeff * atr_bps * math.sqrt(participation), False
        )

    def slipped_price(
        self, ref: Decimal, side: Side, bps: float, spec: InstrumentSpec | None = None
    ) -> Decimal:
        """Reference price moved against the trader by ``bps``; tick-rounded against them."""
        frac = to_decimal(bps) / BPS
        raw = ref * (1 + frac) if side == "buy" else ref * (1 - frac)
        if spec is None:
            return raw
        return spec.round_price(raw, "up" if side == "buy" else "down")

    # ---- funding ----------------------------------------------------------------------
    def funding_payment(self, position_qty: Decimal, price: Decimal, rate: Decimal) -> Decimal:
        """Quote amount *paid* by the position holder (negative = received)."""
        if not self.include_funding:
            return Decimal(0)
        return position_qty * price * rate


def funding_payment(position_qty: float, price: float, rate: float) -> float:
    """Float version of :meth:`CostModel.funding_payment` (paid > 0, received < 0)."""
    return position_qty * price * rate

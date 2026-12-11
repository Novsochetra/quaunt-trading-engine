"""Instruments, data sources and dataset naming for Engine 01.

Dataset ids are ``<kind>.<venue>.<market_type>.<symbol>[.<timeframe or partition>]``, e.g.
``candles.binance.spot.BTCUSDT.1h`` (normalized) or ``raw_klines.binance.usdm_perp.BTCUSDT.4h``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from quantlab.common.timeutils import INTERVAL_SECONDS

MarketType = Literal["spot", "usdm_perp"]

PRODUCER_VERSION = "1.0.0"

# data_sources.source_id values (seeded by migration 0100).
SOURCE_ARCHIVE = "binance_vision_archive"
SOURCE_SPOT_REST = "binance_spot_rest"
SOURCE_USDM_REST = "binance_usdm_rest"


@dataclass(frozen=True)
class Instrument:
    venue: str
    market_type: MarketType
    symbol: str
    base_asset: str
    quote_asset: str

    @property
    def instrument_id(self) -> str:
        return f"{self.venue}:{self.market_type}:{self.symbol}"

    def ref(self) -> dict[str, Any]:
        """``InstrumentRef`` contract payload."""
        return {
            "symbol": self.symbol,
            "base_asset": self.base_asset,
            "quote_asset": self.quote_asset,
            "venue": self.venue,
            "market_type": self.market_type,
        }

    def dataset_id(self, kind: str, suffix: str | None = None) -> str:
        base = f"{kind}.{self.venue}.{self.market_type}.{self.symbol}"
        return f"{base}.{suffix}" if suffix else base


_KNOWN_QUOTES = ("USDT", "USDC", "FDUSD", "BUSD", "BTC")


def instrument(market_type: str, symbol: str = "BTCUSDT") -> Instrument:
    """Build an instrument for ``market_type`` in {'spot', 'usdm_perp'} (Binance only in V1)."""
    if market_type not in ("spot", "usdm_perp"):
        raise ValueError(f"unsupported market type {market_type!r}")
    symbol = symbol.upper()
    for quote in _KNOWN_QUOTES:
        if symbol.endswith(quote) and len(symbol) > len(quote):
            mt: MarketType = "spot" if market_type == "spot" else "usdm_perp"
            return Instrument("binance", mt, symbol, symbol[: -len(quote)], quote)
    raise ValueError(f"cannot split symbol {symbol!r} into base/quote")


def parse_instrument_id(instrument_id: str) -> Instrument:
    """``'binance:spot:BTCUSDT'`` -> :class:`Instrument`."""
    try:
        venue, market_type, symbol = instrument_id.split(":")
    except ValueError:
        raise ValueError(f"invalid instrument id {instrument_id!r}") from None
    if venue != "binance":
        raise ValueError(f"unsupported venue {venue!r}")
    return instrument(market_type, symbol)


SPOT_BTCUSDT = instrument("spot", "BTCUSDT")
PERP_BTCUSDT = instrument("usdm_perp", "BTCUSDT")


def check_timeframe(timeframe: str) -> str:
    if timeframe not in INTERVAL_SECONDS:
        raise ValueError(
            f"unsupported timeframe {timeframe!r}; expected one of {sorted(INTERVAL_SECONDS)}"
        )
    return timeframe


def bars_per_year(timeframe: str) -> float:
    """Bars per 365-day year for a 24/7 market (used for volatility annualisation)."""
    return 365 * 86_400 / INTERVAL_SECONDS[check_timeframe(timeframe)]

"""SYNTHETIC market data generated inside tests (seeded random walks). Not real market data."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import polars as pl

from quantlab.market.candles import resample_candles
from quantlab.strategy.data import StrategyData

UTC_US = pl.Datetime("us", "UTC")
START = datetime(2024, 1, 1, tzinfo=UTC)
PERP_ID = "binance:usdm_perp:BTCUSDT"


def synthetic_candles(
    n: int = 2000,
    seed: int = 7,
    *,
    start: datetime = START,
    price: float = 40_000.0,
    drift: float = 0.0,
    vol: float = 0.006,
    regime_switch: int = 300,
) -> pl.DataFrame:
    """Synthetic 1h candles: GBM with alternating trend segments, tick 0.1 (synthetic)."""
    rng = np.random.default_rng(seed)
    seg = (np.arange(n) // regime_switch) % 3
    mu = np.where(seg == 0, 0.0015, np.where(seg == 1, -0.0012, 0.0)) + drift
    r = mu + vol * rng.standard_normal(n)
    close = price * np.exp(np.cumsum(r))
    open_ = np.concatenate([[price], close[:-1]])
    spread = np.abs(rng.standard_normal(n)) * vol * close * 0.6
    high = np.maximum(open_, close) + spread
    low = np.minimum(open_, close) - np.abs(rng.standard_normal(n)) * vol * close * 0.6
    rnd = lambda x: np.round(x, 1)  # noqa: E731 - tick 0.1
    open_, high, low, close = rnd(open_), rnd(high), rnd(low), rnd(close)
    high = np.maximum.reduce([high, open_, close])
    low = np.minimum.reduce([low, open_, close])
    vol_base = 500 + 200 * rng.random(n)
    times = [start + timedelta(hours=i) for i in range(n)]
    return pl.DataFrame(
        {
            "open_time": times,
            "close_time": [t + timedelta(hours=1) for t in times],
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": vol_base,
            "quote_volume": vol_base * close,
            "trade_count": np.full(n, 1000, dtype=np.int64),
            "taker_buy_base": vol_base * 0.5,
            "taker_buy_quote": vol_base * 0.5 * close,
            "source": ["synthetic"] * n,
            "source_uri": ["synthetic://test"] * n,
            "ingested_at": times,
        }
    ).with_columns(pl.col("open_time", "close_time", "ingested_at").cast(UTC_US))


def synthetic_funding(candles: pl.DataFrame, rate: float = 0.0001) -> pl.DataFrame:
    """Synthetic funding every 8h (00/08/16 UTC) at a constant ``rate``."""
    times = [t for t in candles["open_time"].to_list() if t.hour % 8 == 0]
    return pl.DataFrame(
        {
            "funding_time": times,
            "calc_time": [t + timedelta(milliseconds=5) for t in times],
            "funding_interval_hours": [8] * len(times),
            "funding_rate": [rate] * len(times),
        }
    ).with_columns(pl.col("funding_time", "calc_time").cast(UTC_US))


def synthetic_regime(candles: pl.DataFrame, regime_switch: int = 300) -> pl.DataFrame:
    """Synthetic labels aligned with the generator's segments (known only up to each bar)."""
    n = candles.height
    seg = (np.arange(n) // regime_switch) % 3
    names = np.array(["bullish_low_vol", "bearish_high_vol", "sideways_low_vol"])
    return pl.DataFrame({"close_time": candles["close_time"], "regime_label": names[seg].tolist()})


def synthetic_data(
    n: int = 2000, seed: int = 7, *, funding_rate: float = 0.0001, **kw: float
) -> StrategyData:
    c = synthetic_candles(n, seed, **kw)  # type: ignore[arg-type]
    ctx = resample_candles(c, "1h", "4h")
    return StrategyData(
        instrument_id=PERP_ID,
        timeframe="1h",
        candles=c,
        context_timeframe="4h",
        context=ctx,
        funding=synthetic_funding(c, funding_rate),
        regime=synthetic_regime(c),
        dataset_refs=[
            {
                "dataset_id": "synthetic.candles",
                "dataset_version": 1,
                "content_hash": "0" * 64,
                "uri": "synthetic",
            }
        ],
    )

"""SYNTHETIC test data generators (never real market data; generated inside tests, seeded)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import polars as pl

from quantlab.market.candles import CANDLE_SCHEMA, resample_candles

T0 = datetime(2023, 1, 1, tzinfo=UTC)


def synthetic_candles(
    n: int,
    *,
    seed: int = 0,
    start: datetime = T0,
    hours: int = 1,
    returns: np.ndarray | None = None,
    sigma: float = 0.004,
) -> pl.DataFrame:
    """Canonical-schema SYNTHETIC candles from a seeded log-return series."""
    rng = np.random.default_rng(seed)
    r = rng.normal(0.0, sigma, n) if returns is None else returns
    close = 100.0 * np.exp(np.cumsum(r))
    open_ = np.concatenate([[100.0], close[:-1]])
    wick = np.abs(rng.normal(0, sigma / 2, n))
    high = np.maximum(open_, close) * (1 + wick)
    low = np.minimum(open_, close) * (1 - wick)
    ot = [start + timedelta(hours=hours * i) for i in range(n)]
    vol = rng.uniform(10, 20, n)
    return pl.DataFrame(
        {
            "open_time": ot,
            "close_time": [t + timedelta(hours=hours) for t in ot],
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": vol,
            "quote_volume": vol * close,
            "trade_count": np.full(n, 100, dtype=np.int64),
            "taker_buy_base": vol / 2,
            "taker_buy_quote": vol * close / 2,
            "source": ["synthetic"] * n,
            "source_uri": ["synthetic://test"] * n,
            "ingested_at": ot,
        },
        schema=CANDLE_SCHEMA,
    )


def to_4h(c1h: pl.DataFrame) -> pl.DataFrame:
    return resample_candles(c1h, "1h", "4h")


def synthetic_oi(
    start: datetime, n_5m: int, *, seed: int = 0, values: np.ndarray | None = None
) -> pl.DataFrame:
    """SYNTHETIC 5-minute open interest observations (Engine 01 open_interest schema subset)."""
    rng = np.random.default_rng(seed)
    base = values if values is not None else 1000 * np.exp(np.cumsum(rng.normal(0, 0.002, n_5m)))
    times = [start + timedelta(minutes=5 * i) for i in range(n_5m)]
    return pl.DataFrame(
        {
            "observed_at": times,
            "open_interest_base": base,
            "open_interest_quote": base * 100.0,
        },
        schema={
            "observed_at": pl.Datetime("us", "UTC"),
            "open_interest_base": pl.Float64,
            "open_interest_quote": pl.Float64,
        },
    )


def synthetic_funding(start: datetime, n: int, *, seed: int = 0) -> pl.DataFrame:
    rng = np.random.default_rng(seed)
    ft = [start + timedelta(hours=8 * i) for i in range(n)]
    return pl.DataFrame(
        {
            "funding_time": ft,
            "calc_time": [t + timedelta(milliseconds=7) for t in ft],
            "funding_interval_hours": [8] * n,
            "funding_rate": rng.normal(0.0001, 0.00005, n),
        },
        schema={
            "funding_time": pl.Datetime("us", "UTC"),
            "calc_time": pl.Datetime("us", "UTC"),
            "funding_interval_hours": pl.Int64,
            "funding_rate": pl.Float64,
        },
    )


def planted_returns(
    n: int, signal: np.ndarray, *, effect: float, seed: int, sigma: float = 0.004
) -> np.ndarray:
    """Returns where bar ``t+1`` gets ``+effect`` when ``signal[t]`` is true (SYNTHETIC)."""
    rng = np.random.default_rng(seed)
    r = rng.normal(0.0, sigma, n)
    r[1:] += np.where(signal[:-1], effect, 0.0)
    return r

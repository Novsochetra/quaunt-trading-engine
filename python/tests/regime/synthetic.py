"""SYNTHETIC data generators for Engine 04 tests (not market data; generated in-process).

Prices follow a seeded regime-switching geometric random walk so that trend and volatility
regimes exist; nothing here pretends to be real Binance data.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import polars as pl

from quantlab.regime.features import FeatureConfig

T0 = datetime(2023, 1, 1, tzinfo=UTC)
UTC_US = pl.Datetime("us", "UTC")

# Small windows keep warm-up short in tests (defaults need ~2,233 bars of warm-up).
FAST_FEATURES = FeatureConfig(
    vol_lookback=300, liquidity_lookback=100, funding_lookback=20, funding_min_samples=10
)


def synthetic_candles(n: int, seed: int = 1, start: datetime = T0, hours: int = 1) -> pl.DataFrame:
    """Canonical candle frame (SYNTHETIC) with alternating drift/volatility regimes."""
    rng = np.random.default_rng(seed)
    block = 300
    drift_choices = np.array([0.0008, -0.0008, 0.0])
    vol_choices = np.array([0.003, 0.012])
    drifts = np.repeat(rng.choice(drift_choices, size=n // block + 1), block)[:n]
    vols = np.repeat(rng.choice(vol_choices, size=n // block + 1), block)[:n]
    r = rng.normal(drifts, vols)
    close = 20_000 * np.exp(np.cumsum(r))
    open_ = np.r_[20_000.0, close[:-1]]
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.001, n)))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.001, n)))
    vol = rng.uniform(100, 200, n)
    step = timedelta(hours=hours)
    ot = [start + i * step for i in range(n)]
    return pl.DataFrame(
        {
            "open_time": ot,
            "close_time": [t + step for t in ot],
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": vol,
            "quote_volume": vol * close,
            "trade_count": np.full(n, 1000, dtype=np.int64),
            "taker_buy_base": vol / 2,
            "taker_buy_quote": vol * close / 2,
            "source": ["synthetic"] * n,
            "source_uri": ["synthetic://test"] * n,
            "ingested_at": [start] * n,
        }
    ).with_columns(
        pl.col("open_time").cast(UTC_US),
        pl.col("close_time").cast(UTC_US),
        pl.col("ingested_at").cast(UTC_US),
    )


def perturb_after(candles: pl.DataFrame, cut: datetime, seed: int = 99) -> pl.DataFrame:
    """Replace every candle with ``open_time >= cut`` by different (SYNTHETIC) values."""
    rng = np.random.default_rng(seed)
    mask = candles["open_time"] >= cut
    k = int(mask.sum())
    factor = np.exp(np.cumsum(rng.normal(0.01, 0.05, k)))  # wild, trending changes
    f = pl.Series(np.ones(candles.height))
    f[np.flatnonzero(mask.to_numpy())] = factor
    return candles.with_columns(
        (pl.col(c) * f).alias(c) for c in ("open", "high", "low", "close")
    ).with_columns(pl.col("volume") * pl.when(mask).then(3.0).otherwise(1.0))


def synthetic_funding(start: datetime, n_events: int, seed: int = 5) -> pl.DataFrame:
    """SYNTHETIC 8-hourly funding events (calc_time a few ms after the hour)."""
    rng = np.random.default_rng(seed)
    ft = [start + timedelta(hours=8 * i) for i in range(n_events)]
    return pl.DataFrame(
        {
            "funding_time": ft,
            "calc_time": [t + timedelta(milliseconds=7) for t in ft],
            "funding_interval_hours": [8] * n_events,
            "funding_rate": rng.normal(0.0001, 0.00005, n_events),
            "source_uri": ["synthetic://funding"] * n_events,
        }
    ).with_columns(pl.col("funding_time").cast(UTC_US), pl.col("calc_time").cast(UTC_US))


def synthetic_open_interest(start: datetime, n_obs: int, seed: int = 6) -> pl.DataFrame:
    """SYNTHETIC 5-minute open-interest observations."""
    rng = np.random.default_rng(seed)
    t = [start + timedelta(minutes=5 * i) for i in range(n_obs)]
    oi = 80_000 * np.exp(np.cumsum(rng.normal(0, 0.001, n_obs)))
    return pl.DataFrame(
        {"observed_at": t, "open_interest_base": oi, "open_interest_quote": oi * 20_000}
    ).with_columns(pl.col("observed_at").cast(UTC_US))


def synthetic_book_depth(start: datetime, n_obs: int, seed: int = 7) -> pl.DataFrame:
    """SYNTHETIC hourly book-depth metrics (``book_depth_metrics`` output columns)."""
    rng = np.random.default_rng(seed)
    t = [start + timedelta(hours=i, minutes=59) for i in range(n_obs)]
    bid = rng.lognormal(18, 0.3, n_obs)
    ask = rng.lognormal(18, 0.3, n_obs)
    return pl.DataFrame(
        {"observed_at": t, "notional_m1pct": bid, "notional_p1pct": ask}
    ).with_columns(pl.col("observed_at").cast(UTC_US))

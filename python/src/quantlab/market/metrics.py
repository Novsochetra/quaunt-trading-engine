"""Deterministic market metrics on closed candles (formulas in :mod:`quantlab.market.features`).

Guarantees (property-tested):

* **No look-ahead**: the value at bar ``t`` depends only on bars ``<= t``; appending or changing
  later bars never changes earlier values.
* **No silent filling**: candles are placed on the regular interval grid; a missing bar is null
  and every window touching it yields null (recursive averages restart after a gap).
* Pure function of its input frame (no clock, no I/O, no randomness).
"""

from __future__ import annotations

import math

import numpy as np
import polars as pl

from quantlab.common.timeutils import interval_ms
from quantlab.market.candles import UTC_US
from quantlab.market.features import (
    ATR_N,
    CANDLE_FEATURES,
    COMPRESSION_PCTILE,
    EMA_WINDOWS,
    EXPANSION_PCTILE,
    PCTILE_LOOKBACK,
    PCTILE_RV,
    RELVOL_WINDOWS,
    ROC_WINDOWS,
    RV_WINDOWS,
    SMA_WINDOWS,
)
from quantlab.market.instruments import bars_per_year

METRIC_COLUMNS: tuple[str, ...] = tuple(f.name for f in CANDLE_FEATURES)


def seeded_recursive_mean(x: np.ndarray, n: int, alpha: float) -> np.ndarray:
    """Recursive average ``m_t = m_{t-1} + alpha (x_t - m_{t-1})`` seeded with the simple mean
    of the first ``n`` values of each NaN-free segment (NaN restarts the recursion)."""
    out = np.full(x.shape, np.nan)
    run = 0
    acc = 0.0
    prev = math.nan
    for i, v in enumerate(x):
        if not math.isfinite(v):
            run, acc, prev = 0, 0.0, math.nan
            continue
        run += 1
        if run < n:
            acc += v
        elif run == n:
            prev = (acc + v) / n
            out[i] = prev
        else:
            prev = prev + alpha * (v - prev)
            out[i] = prev
    return out


def trailing_percentile(x: np.ndarray, lookback: int, chunk: int = 4096) -> np.ndarray:
    """Fraction of the previous ``lookback`` values that are <= the current value.

    Strictly past values only; NaN if the current value or any of the window is NaN.
    """
    n = x.size
    out = np.full(n, np.nan)
    if n <= lookback:
        return out
    windows = np.lib.stride_tricks.sliding_window_view(x[:-1], lookback)  # windows[j] = x[j:j+L]
    for s in range(0, windows.shape[0], chunk):
        w = windows[s : s + chunk]
        cur = x[lookback + s : lookback + s + w.shape[0]]
        valid = np.isfinite(cur) & np.isfinite(w).all(axis=1)
        frac = (w <= cur[:, None]).mean(axis=1)
        out[lookback + s : lookback + s + w.shape[0]] = np.where(valid, frac, np.nan)
    return out


def to_grid(candles: pl.DataFrame, timeframe: str) -> pl.DataFrame:
    """Place candles on the regular grid between first and last open time (missing -> null)."""
    if candles.height == 0:
        return candles.with_columns(pl.lit(False).alias("is_missing"))
    c = candles.sort("open_time")
    if c["open_time"].n_unique() != c.height:
        raise ValueError("candles must have unique open_time")
    step = interval_ms(timeframe) * 1000
    first = int(c["open_time"].cast(pl.Int64)[0])
    last = int(c["open_time"].cast(pl.Int64)[-1])
    if (first % step) or (last % step):
        raise ValueError(f"open times not aligned to {timeframe}")
    grid = pl.DataFrame(
        {"open_time": pl.Series(range(first, last + step, step), dtype=pl.Int64).cast(UTC_US)}
    )
    out = grid.join(c, on="open_time", how="left")
    return out.with_columns(
        is_missing=pl.col("close").is_null(),
        close_time=pl.col("open_time") + pl.duration(milliseconds=interval_ms(timeframe)),
    )


def compute_metrics(
    candles: pl.DataFrame, timeframe: str, *, include_missing_rows: bool = False
) -> pl.DataFrame:
    """Compute every registered candle metric.

    Input: canonical candle frame (``open_time``, ``high``, ``low``, ``close``, ``volume``,
    ``taker_buy_base``; closed candles only). Output: ``open_time``, ``close_time``, ``close``,
    ``is_missing`` and one Float64 column per metric (named like the feature), one row per input
    candle (plus null rows for missing grid bars when ``include_missing_rows``). The value at a
    row is known at that row's ``close_time``.
    """
    g = to_grid(candles, timeframe)
    if g.height == 0:
        return g.select("open_time", "close_time", "close", "is_missing")
    ann = math.sqrt(bars_per_year(timeframe))
    c, h, lo, v = pl.col("close"), pl.col("high"), pl.col("low"), pl.col("volume")
    prev_c = c.shift(1)
    g = g.with_columns(
        return_1=c / prev_c - 1,
        log_return_1=(c / prev_c).log(),
        hl_range_pct=(h - lo) / c,
        true_range=pl.when(prev_c.is_null() | c.is_null())
        .then(None)
        .otherwise(pl.max_horizontal(h - lo, (h - prev_c).abs(), (lo - prev_c).abs())),
        taker_buy_ratio=pl.when(v > 0).then(pl.col("taker_buy_base") / v).otherwise(None),
    )
    exprs: list[pl.Expr] = []
    for n in RV_WINDOWS:
        exprs.append(
            (pl.col("log_return_1").rolling_std(n, min_samples=n, ddof=1) * ann).alias(
                f"realized_vol_{n}"
            )
        )
    for n in SMA_WINDOWS:
        sma = c.rolling_mean(n, min_samples=n)
        exprs += [sma.alias(f"sma_{n}"), (c / sma - 1).alias(f"dist_sma_{n}")]
    for n in ROC_WINDOWS:
        exprs.append((c / c.shift(n) - 1).alias(f"roc_{n}"))
    for n in RELVOL_WINDOWS:
        base = v.shift(1).rolling_mean(n, min_samples=n)
        exprs.append(pl.when(base > 0).then(v / base).otherwise(None).alias(f"relative_volume_{n}"))
    vmean = v.shift(1).rolling_mean(168, min_samples=168)
    vstd = v.shift(1).rolling_std(168, min_samples=168, ddof=1)
    exprs.append(
        pl.when(vstd > 0).then((v - vmean) / vstd).otherwise(None).alias("volume_zscore_168")
    )
    g = g.with_columns(exprs)

    tr = g["true_range"].cast(pl.Float64).fill_null(np.nan).to_numpy()
    atr = seeded_recursive_mean(tr, ATR_N, 1.0 / ATR_N)
    close_np = g["close"].cast(pl.Float64).fill_null(np.nan).to_numpy()
    cols: dict[str, np.ndarray] = {f"atr_{ATR_N}": atr, f"atr_pct_{ATR_N}": atr / close_np}
    for n in EMA_WINDOWS:
        cols[f"ema_{n}"] = seeded_recursive_mean(close_np, n, 2.0 / (n + 1))
    rv = g[f"realized_vol_{PCTILE_RV}"].cast(pl.Float64).fill_null(np.nan).to_numpy()
    pct = trailing_percentile(rv, PCTILE_LOOKBACK)
    cols[f"realized_vol_{PCTILE_RV}_pctile_{PCTILE_LOOKBACK}"] = pct
    with np.errstate(invalid="ignore"):
        cols["vol_compression_flag"] = np.where(
            np.isfinite(pct), (pct <= COMPRESSION_PCTILE).astype(float), np.nan
        )
        cols["vol_expansion_flag"] = np.where(
            np.isfinite(pct), (pct >= EXPANSION_PCTILE).astype(float), np.nan
        )
    g = g.with_columns(
        pl.Series(k, arr, dtype=pl.Float64, nan_to_null=True) for k, arr in cols.items()
    )
    g = g.with_columns(
        sma_slope_50=pl.col("sma_50") / pl.col("sma_50").shift(10) - 1,
        ema_slope_20=pl.col("ema_20") / pl.col("ema_20").shift(5) - 1,
    )
    out = g.select(
        "open_time",
        "close_time",
        "close",
        "is_missing",
        *[pl.col(m).cast(pl.Float64).fill_nan(None) for m in METRIC_COLUMNS],
    )
    if not include_missing_rows:
        out = out.filter(~pl.col("is_missing"))
    return out

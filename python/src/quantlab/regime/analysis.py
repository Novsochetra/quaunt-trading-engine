"""Regime performance analyzer (Engine 04, module 7).

Evaluates labels against what happened *after* them (out-of-sample with respect to the label):

* forward log return over ``h`` bars: ``ln(c_{t+h} / c_t)`` (from the close at which the label
  became known); null if bar ``t+h`` is missing;
* forward realized volatility: annualised std of the next 24 one-bar log returns
  ``r_{t+1} .. r_{t+24}`` (null if any is missing).

Forward quantities are evaluation targets only - they never feed features or model fitting.
Per-label means of overlapping ``h``-bar returns are autocorrelated, so t-statistics use
Newey-West (HAC, ``maxlags = h``) standard errors on the label's subsample in time order; they
are descriptive (no multiple-testing correction) and must not be read as proven edges.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import polars as pl
from sklearn.metrics import cohen_kappa_score

from quantlab.common.timeutils import interval_ms
from quantlab.market.candles import UTC_US
from quantlab.market.instruments import bars_per_year
from quantlab.regime.labels import UNKNOWN
from quantlab.regime.transitions import stability, transition_matrix

FWD_VOL_BARS = 24


def add_forward_outcomes(
    frame: pl.DataFrame, timeframe: str, horizons: tuple[int, ...] = (1, 24)
) -> pl.DataFrame:
    """Add ``fwd_ret_{h}`` (log) and ``fwd_vol_24`` (annualised) to a classification frame."""
    step = interval_ms(timeframe) * 1000
    f = frame.sort("open_time")
    if f.height == 0:
        return f.with_columns(
            *[pl.lit(None, pl.Float64).alias(f"fwd_ret_{h}") for h in horizons],
            pl.lit(None, pl.Float64).alias(f"fwd_vol_{FWD_VOL_BARS}"),
        )
    first = int(f["open_time"].cast(pl.Int64)[0])
    last = int(f["open_time"].cast(pl.Int64)[-1])
    grid = pl.DataFrame(
        {"open_time": pl.Series(range(first, last + step, step), dtype=pl.Int64).cast(UTC_US)}
    )
    g = grid.join(f.select("open_time", "close"), on="open_time", how="left")
    lr = (pl.col("close") / pl.col("close").shift(1)).log()
    ann = math.sqrt(bars_per_year(timeframe))
    g = g.with_columns(
        *[
            (pl.col("close").shift(-h) / pl.col("close")).log().alias(f"fwd_ret_{h}")
            for h in horizons
        ],
        (lr.rolling_std(FWD_VOL_BARS, min_samples=FWD_VOL_BARS).shift(-FWD_VOL_BARS) * ann).alias(
            f"fwd_vol_{FWD_VOL_BARS}"
        ),
    ).drop("close")
    return f.join(g, on="open_time", how="left")


def newey_west_tstat(y: np.ndarray, lags: int) -> float | None:
    """t-statistic of the mean of ``y`` with Newey-West (Bartlett) standard errors."""
    n = y.size
    if n < max(10, 2 * lags + 2):
        return None
    e = y - y.mean()
    s = float(e @ e) / n
    for lag in range(1, lags + 1):
        w = 1 - lag / (lags + 1)
        s += 2 * w * float(e[lag:] @ e[:-lag]) / n
    if s <= 0:
        return None
    return float(y.mean() / math.sqrt(s / n))


def forward_stats(
    frame: pl.DataFrame,
    timeframe: str,
    column: str = "regime_label",
    horizons: tuple[int, ...] = (1, 24),
) -> pl.DataFrame:
    """Per-label forward-return and forward-volatility statistics (known labels only)."""
    f = (
        frame
        if f"fwd_ret_{horizons[0]}" in frame.columns
        else add_forward_outcomes(frame, timeframe, horizons)
    )
    f = f.filter(pl.col(column) != UNKNOWN).sort("open_time")
    rows: list[dict[str, Any]] = []
    vol_col = f"fwd_vol_{FWD_VOL_BARS}"
    for label in sorted(f[column].unique().to_list()):
        sub = f.filter(pl.col(column) == label)
        row: dict[str, Any] = {column: label, "bars": sub.height}
        for h in horizons:
            y = sub[f"fwd_ret_{h}"].drop_nulls().to_numpy()
            row[f"n_{h}"] = int(y.size)
            row[f"mean_bps_{h}"] = round(float(y.mean()) * 1e4, 3) if y.size else None
            row[f"std_bps_{h}"] = round(float(y.std(ddof=1)) * 1e4, 3) if y.size > 1 else None
            row[f"hit_rate_{h}"] = round(float((y > 0).mean()), 4) if y.size else None
            t = newey_west_tstat(y, h)
            row[f"nw_t_{h}"] = round(t, 3) if t is not None else None
        v = sub[vol_col].drop_nulls().to_numpy()
        row["mean_fwd_vol_24"] = round(float(v.mean()), 5) if v.size else None
        rows.append(row)
    return pl.DataFrame(rows) if rows else pl.DataFrame({column: []})


def vol_separation(frame: pl.DataFrame, timeframe: str) -> dict[str, Any]:
    """Does the volatility bucket anticipate realized volatility? Mean forward 24-bar vol in
    high-vol vs low-vol labels (ratio > 1 means high-vol labels precede higher volatility)."""
    f = (
        frame
        if f"fwd_vol_{FWD_VOL_BARS}" in frame.columns
        else add_forward_outcomes(frame, timeframe)
    )
    col = f"fwd_vol_{FWD_VOL_BARS}"
    hi = f.filter(pl.col("regime_label").str.ends_with("_high_vol"))[col].drop_nulls()
    lo = f.filter(pl.col("regime_label").str.ends_with("_low_vol"))[col].drop_nulls()
    if hi.len() == 0 or lo.len() == 0:
        return {"high_vol_mean": None, "low_vol_mean": None, "ratio": None}
    h, low = float(hi.mean()), float(lo.mean())  # type: ignore[arg-type]
    return {
        "high_vol_mean": round(h, 5),
        "low_vol_mean": round(low, 5),
        "ratio": round(h / low, 4) if low > 0 else None,
    }


def trend_separation(frame: pl.DataFrame, timeframe: str, horizon: int = 24) -> dict[str, Any]:
    """Mean forward ``horizon``-bar log return (bps) after bullish vs bearish labels."""
    f = (
        frame
        if f"fwd_ret_{horizon}" in frame.columns
        else add_forward_outcomes(frame, timeframe, (horizon,))
    )
    col = f"fwd_ret_{horizon}"
    out: dict[str, Any] = {}
    for side in ("bullish", "bearish", "sideways"):
        y = f.filter(pl.col("regime_label").str.starts_with(side))[col].drop_nulls().to_numpy()
        out[f"{side}_mean_bps"] = round(float(y.mean()) * 1e4, 3) if y.size else None
        t = newey_west_tstat(y, horizon)
        out[f"{side}_nw_t"] = round(t, 3) if t is not None else None
        out[f"{side}_n"] = int(y.size)
    return out


def by_period(frame: pl.DataFrame, timeframe: str, period: str = "year") -> list[dict[str, Any]]:
    """Label distribution, switching and outcome separation per calendar period."""
    if period not in ("year", "quarter"):
        raise ValueError("period must be 'year' or 'quarter'")
    f = add_forward_outcomes(frame, timeframe) if "fwd_ret_24" not in frame.columns else frame
    key = pl.col("open_time").dt.year().cast(pl.String)
    if period == "quarter":
        key = key + pl.lit("Q") + pl.col("open_time").dt.quarter().cast(pl.String)
    f = f.with_columns(key.alias("_period"))
    out: list[dict[str, Any]] = []
    for p in sorted(f["_period"].unique().to_list()):
        sub = f.filter(pl.col("_period") == p).drop("_period")
        st = stability(sub)
        out.append(
            {
                "period": p,
                "rows": st["rows"],
                "coverage": st["coverage"],
                "switches_per_1000_bars": st["switches_per_1000_bars"],
                "mean_dwell_bars": st["mean_dwell_bars"],
                "label_distribution": st["label_distribution"],
                "vol_separation": vol_separation(sub, timeframe),
                "trend_separation_24": trend_separation(sub, timeframe),
            }
        )
    return out


def evaluate(frame: pl.DataFrame, timeframe: str) -> dict[str, Any]:
    """Full report for one model's classification frame."""
    f = add_forward_outcomes(frame, timeframe)
    return {
        "stability": stability(f),
        "trend_state_stability": stability(f, "trend_state"),
        "volatility_state_stability": stability(f, "volatility_state"),
        "forward_stats": forward_stats(f, timeframe).to_dicts(),
        "vol_separation": vol_separation(f, timeframe),
        "trend_separation_24": trend_separation(f, timeframe),
        "transition_matrix": transition_matrix(f, timeframe).to_dicts(),
        "by_year": by_period(f, timeframe, "year"),
    }


def compare_models(
    frames: dict[str, pl.DataFrame], timeframe: str, reference: str = "rules"
) -> dict[str, Any]:
    """Compare models on the common window where every model has a known label.

    Returns per-model stability, label distribution, outcome separation and agreement (share
    of identical combined labels, Cohen's kappa) with ``reference``.
    """
    if not frames:
        return {}
    keys = None
    for f in frames.values():
        k = f.filter(pl.col("regime_label") != UNKNOWN).select("open_time")
        keys = k if keys is None else keys.join(k, on="open_time", how="inner")
    assert keys is not None
    # Forward outcomes come from each model's full frame (all closes), then are windowed.
    common = {
        name: keys.join(add_forward_outcomes(f, timeframe), on="open_time", how="left").sort(
            "open_time"
        )
        for name, f in frames.items()
    }
    window = {
        "bars": keys.height,
        "start": str(keys["open_time"].min()) if keys.height else None,
        "end": str(keys["open_time"].max()) if keys.height else None,
    }
    out: dict[str, Any] = {"common_window": window, "models": {}}
    ref = common.get(reference)
    for name, g in common.items():
        entry: dict[str, Any] = {
            "stability": stability(g),
            "full_sample_stability": stability(frames[name]),
            "vol_separation": vol_separation(g, timeframe),
            "trend_separation_24": trend_separation(g, timeframe),
            "forward_stats": forward_stats(g, timeframe).to_dicts(),
        }
        if ref is not None and keys.height:
            a = ref["regime_label"].to_list()
            b = g["regime_label"].to_list()
            entry["agreement_with_" + reference] = round(
                float(np.mean([x == y for x, y in zip(a, b, strict=True)])), 4
            )
            entry["kappa_with_" + reference] = (
                round(float(cohen_kappa_score(a, b)), 4) if name != reference else 1.0
            )
        out["models"][name] = entry
    return out

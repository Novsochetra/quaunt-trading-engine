"""Transition detector and switching statistics (Engine 04, module 5).

Definitions (used everywhere, including the model comparison):

* A **run** is a maximal sequence of consecutive *known* observations (``unknown`` rows are
  skipped, missing bars do not exist) with the same label.
* A **transition** is the first observation of a new run; it records the previous label, when
  the previous run started, its length in known bars (``previous_dwell_bars``) and the number of
  bars between the two runs that were unknown or missing (``gap_bars``; consumers may ignore
  transitions across long gaps).
* ``switches = runs - 1``; switch rate is per 1,000 known bars; dwell = run length in bars (the
  first and last runs are truncated by the sample and still counted).
"""

from __future__ import annotations

from typing import Any

import numpy as np
import polars as pl

from quantlab.common.timeutils import interval_delta, interval_ms
from quantlab.regime.labels import UNKNOWN

TRANSITION_SCHEMA = pl.Schema(
    {
        "transition_time": pl.Datetime("us", "UTC"),
        "from_label": pl.String(),
        "to_label": pl.String(),
        "previous_started_at": pl.Datetime("us", "UTC"),
        "previous_dwell_bars": pl.Int64(),
        "gap_bars": pl.Int64(),
        "confidence": pl.Float64(),
    }
)


def _runs(frame: pl.DataFrame, column: str) -> pl.DataFrame:
    known = frame.filter(pl.col(column) != UNKNOWN).sort("close_time")
    if known.height == 0:
        return pl.DataFrame(
            schema={
                "run": pl.UInt32,
                "label": pl.String,
                "start": pl.Datetime("us", "UTC"),
                "end": pl.Datetime("us", "UTC"),
                "bars": pl.UInt32,
                "first_confidence": pl.Float64,
            }
        )
    has_conf = "confidence" in known.columns
    known = known.with_columns(
        (pl.col(column) != pl.col(column).shift(1)).fill_null(True).cum_sum().alias("run")
    )
    return (
        known.group_by("run", maintain_order=True)
        .agg(
            pl.col(column).first().alias("label"),
            pl.col("close_time").first().alias("start"),
            pl.col("close_time").last().alias("end"),
            pl.len().alias("bars"),
            (pl.col("confidence").first() if has_conf else pl.lit(None, pl.Float64)).alias(
                "first_confidence"
            ),
        )
        .sort("run")
    )


def detect_transitions(
    frame: pl.DataFrame, timeframe: str = "1h", column: str = "regime_label"
) -> pl.DataFrame:
    """Transitions of ``column`` in a classification frame (see module docstring)."""
    runs = _runs(frame, column)
    if runs.height < 2:
        return pl.DataFrame(schema=TRANSITION_SCHEMA)
    interval_us = interval_ms(timeframe) * 1000
    prev = runs.shift(1)
    out = runs.with_columns(
        prev["label"].alias("from_label"),
        prev["start"].alias("previous_started_at"),
        prev["bars"].cast(pl.Int64).alias("previous_dwell_bars"),
        ((pl.col("start").cast(pl.Int64) - prev["end"].cast(pl.Int64)) // interval_us - 1).alias(
            "gap_bars"
        ),
    ).slice(1)
    return out.select(
        pl.col("start").alias("transition_time"),
        "from_label",
        pl.col("label").alias("to_label"),
        "previous_started_at",
        "previous_dwell_bars",
        pl.col("gap_bars").cast(pl.Int64),
        pl.col("first_confidence").alias("confidence"),
    )


def stability(frame: pl.DataFrame, column: str = "regime_label") -> dict[str, Any]:
    """Coverage, switch count/rate, dwell statistics and label distribution of ``column``."""
    n = frame.height
    known = frame.filter(pl.col(column) != UNKNOWN)
    runs = _runs(frame, column)
    bars = runs["bars"].to_numpy().astype(float) if runs.height else np.array([])
    switches = max(runs.height - 1, 0)
    dist = (
        known.group_by(column)
        .len()
        .sort(column)
        .with_columns((pl.col("len") / max(known.height, 1)).alias("share"))
        if known.height
        else pl.DataFrame({column: [], "share": []})
    )
    return {
        "rows": n,
        "known_rows": known.height,
        "coverage": round(known.height / n, 6) if n else 0.0,
        "switches": switches,
        "switches_per_1000_bars": round(1000 * switches / known.height, 4)
        if known.height
        else None,
        "runs": runs.height,
        "mean_dwell_bars": round(float(bars.mean()), 3) if bars.size else None,
        "median_dwell_bars": float(np.median(bars)) if bars.size else None,
        "share_runs_le_3_bars": round(float((bars <= 3).mean()), 4) if bars.size else None,
        "label_distribution": {
            str(r[column]): round(float(r["share"]), 6) for r in dist.iter_rows(named=True)
        },
    }


def transition_matrix(
    frame: pl.DataFrame, timeframe: str = "1h", column: str = "regime_label"
) -> pl.DataFrame:
    """Empirical one-bar transition counts/probabilities between consecutive known bars that are
    adjacent in time (no unknown or missing bar in between)."""
    f = frame.sort("close_time")
    nxt = f.select(
        pl.col(column).alias("from_label"),
        pl.col(column).shift(-1).alias("to_label"),
        (pl.col("close_time").shift(-1) - pl.col("close_time") == interval_delta(timeframe)).alias(
            "_adjacent"
        ),
    )
    pairs = nxt.filter(
        pl.col("_adjacent")
        & (pl.col("from_label") != UNKNOWN)
        & (pl.col("to_label") != UNKNOWN)
        & pl.col("to_label").is_not_null()
    )
    if pairs.height == 0:
        return pl.DataFrame(
            schema={
                "from_label": pl.String,
                "to_label": pl.String,
                "count": pl.UInt32,
                "probability": pl.Float64,
            }
        )
    counts = pairs.group_by("from_label", "to_label").agg(pl.len().alias("count"))
    return counts.with_columns(
        (pl.col("count") / pl.col("count").sum().over("from_label")).alias("probability")
    ).sort("from_label", "to_label")

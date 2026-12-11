"""Dataset & feature selector: point-in-time analysis frames.

An *analysis frame* has one row per bar of the experiment timeframe on the regular interval grid
(missing candles stay null; never filled) with

* ``open_time``, ``close_time``, ``close``, ``is_missing``, ``bar_number`` (absolute bar index
  since the epoch; used for non-overlapping sampling),
* one column per feature ref (column name = feature name without version). A value at row ``t``
  depends only on information available at ``close_time_t`` (closed bars ``<= t``; last
  *closed* higher-timeframe bar; derivatives observations with ``observed_at/calc_time <=
  close_time_t``),
* one label column per horizon ``h``: ``fwd_<kind>_<h>``, computed **only** from bars
  ``t+1 .. t+h`` (plus ``close_t``) and never used as a feature.

Alignment rules (tested):

* 4h -> 1h: at a 1h bar closing at ``T`` the context value is that of the 4h bar closing at
  ``floor(T, 4h)`` (the last closed 4h bar); if that 4h bar is missing the value is null.
* Open interest: latest 5-minute observation with ``observed_at <= T`` and at most
  ``OI_TOLERANCE_MINUTES`` old.
* Funding: latest settlement with ``calc_time <= T`` and at most one funding interval + 1h old.
* Time range ``[start, end)``: inputs are truncated to bars closing at or before ``end`` before
  any computation (labels near ``end`` are null rather than using later data); bars before
  ``start`` are used only as feature warm-up history.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import polars as pl

from quantlab.common.timeutils import ensure_utc, interval_ms
from quantlab.market.candles import UTC_US
from quantlab.market.instruments import bars_per_year
from quantlab.market.metrics import compute_metrics
from quantlab.research.features import (
    OI_CHANGE_BARS,
    OI_TOLERANCE_MINUTES,
    ResolvedFeature,
    resolve_feature,
)

LABEL_KINDS = ("log_return", "abs_log_return", "realized_vol", "realized_vol_log_ratio")


class FrameError(ValueError):
    pass


@dataclass(frozen=True)
class LabelSpec:
    """Parsed ``label_definition``: ``kind[; key=value]*`` e.g. ``log_return`` or
    ``car_log_return; pre=24`` (event studies)."""

    kind: str
    params: dict[str, str] = field(default_factory=dict)

    def column(self, horizon: int) -> str:
        return f"fwd_{self.kind}_{horizon}"


def parse_label(text: str) -> LabelSpec:
    parts = [p.strip() for p in text.split(";") if p.strip()]
    if not parts:
        raise FrameError("empty label_definition")
    params: dict[str, str] = {}
    for p in parts[1:]:
        key, sep, value = p.partition("=")
        if not sep:
            raise FrameError(f"invalid label parameter {p!r} (expected key=value)")
        params[key.strip()] = value.strip()
    return LabelSpec(parts[0], params)


@dataclass(frozen=True)
class MarketInputs:
    """Canonical input frames for one experiment (already loaded and hash-verified).

    * ``candles``: canonical candle frame of the experiment timeframe (Engine 01 schema).
    * ``context_candles``: ``{'4h': frame, '1d': frame}`` for ``h4_*`` / ``d1_*`` features.
    * ``open_interest``: Engine 01 ``open_interest.*.5m`` frame (``observed_at``, ...).
    * ``funding``: Engine 01 ``funding_rates.*`` frame (``calc_time``, ``funding_rate`` ...).
    * ``extra``: externally supplied point-in-time columns keyed by ``open_time`` (e.g. regime
      labels from Engine 04); the supplier is responsible for their availability time.
    """

    timeframe: str
    candles: pl.DataFrame
    context_candles: dict[str, pl.DataFrame] = field(default_factory=dict)
    open_interest: pl.DataFrame | None = None
    funding: pl.DataFrame | None = None
    extra: pl.DataFrame | None = None

    def truncated(self, end: datetime | None) -> MarketInputs:
        """Drop everything not known by ``end`` (bars closing after ``end``, later
        observations)."""
        if end is None:
            return self
        end = ensure_utc(end)
        oi = self.open_interest
        fu = self.funding
        return MarketInputs(
            self.timeframe,
            self.candles.filter(pl.col("close_time") <= end),
            {k: v.filter(pl.col("close_time") <= end) for k, v in self.context_candles.items()},
            None if oi is None else oi.filter(pl.col("observed_at") <= end),
            None if fu is None else fu.filter(pl.col("calc_time") <= end),
            self.extra,
        )


@dataclass(frozen=True)
class AnalysisFrame:
    frame: pl.DataFrame
    timeframe: str
    feature_columns: tuple[str, ...]
    label: LabelSpec
    label_columns: dict[int, str]
    features: tuple[ResolvedFeature, ...]


# ------------------------------------------------------------------------------ alignment
def _floor_us(col: str, step_us: int) -> pl.Expr:
    return ((pl.col(col).cast(pl.Int64) // step_us) * step_us).cast(UTC_US)


def align_last_closed(
    base: pl.DataFrame, htf_values: pl.DataFrame, htf_timeframe: str, columns: list[str]
) -> pl.DataFrame:
    """For every ``base`` row (``close_time``), the ``columns`` of the last *closed*
    higher-timeframe bar: the HTF bar with ``close_time == floor(base.close_time, htf)``.

    Returns ``base`` with the aligned columns (null when that HTF bar is missing)."""
    step = interval_ms(htf_timeframe) * 1000
    keyed = base.with_columns(_floor_us("close_time", step).alias("_htf_close"))
    right = htf_values.select(pl.col("close_time").alias("_htf_close"), *columns)
    return keyed.join(right, on="_htf_close", how="left").drop("_htf_close")


def asof_values(
    base: pl.DataFrame,
    series: pl.DataFrame,
    time_col: str,
    columns: list[str],
    tolerance: timedelta,
) -> pl.DataFrame:
    """Latest ``series`` row with ``time_col <= base.close_time`` and age ``<= tolerance``."""
    right = series.select(pl.col(time_col).alias("_obs_time"), *columns).sort("_obs_time")
    left = base.sort("close_time")
    joined = left.join_asof(right, left_on="close_time", right_on="_obs_time", strategy="backward")
    stale = pl.col("_obs_time").is_null() | (pl.col("close_time") - pl.col("_obs_time") > tolerance)
    return joined.with_columns(
        [pl.when(stale).then(None).otherwise(pl.col(c)).alias(c) for c in columns]
    ).drop("_obs_time")


# ------------------------------------------------------------------------------- features
def build_feature_frame(inputs: MarketInputs, feature_refs: list[str]) -> pl.DataFrame:
    """Grid frame with ``open_time, close_time, close, is_missing, bar_number`` + features."""
    tf = inputs.timeframe
    resolved = [resolve_feature(r) for r in feature_refs]
    m = compute_metrics(inputs.candles, tf, include_missing_rows=True)
    if m.height == 0:
        raise FrameError("no candles in the selected range")
    step_us = interval_ms(tf) * 1000
    candle_cols = [f.base_feature for f in resolved if f.kind == "candle"]
    out = m.select(
        "open_time",
        "close_time",
        "close",
        "is_missing",
        (pl.col("open_time").cast(pl.Int64) // step_us).alias("bar_number"),
        *candle_cols,
    )
    # higher-timeframe context
    by_tf: dict[str, list[ResolvedFeature]] = {}
    for f in resolved:
        if f.kind == "htf" and f.htf_timeframe is not None:
            by_tf.setdefault(f.htf_timeframe, []).append(f)
    for htf, feats in sorted(by_tf.items()):
        if interval_ms(htf) <= interval_ms(tf):
            raise FrameError(f"context timeframe {htf} must be coarser than {tf}")
        ctx = inputs.context_candles.get(htf)
        if ctx is None:
            raise FrameError(f"features {[f.ref for f in feats]} need {htf} candles")
        hm = compute_metrics(ctx, htf, include_missing_rows=True)
        hm = hm.select("close_time", *[pl.col(f.base_feature).alias(f.name) for f in feats])
        out = align_last_closed(out, hm, htf, [f.name for f in feats])
    # derivatives
    oi_feats = [f for f in resolved if f.kind == "open_interest"]
    if oi_feats:
        if inputs.open_interest is None:
            raise FrameError(f"features {[f.ref for f in oi_feats]} need open interest data")
        out = asof_values(
            out,
            inputs.open_interest,
            "observed_at",
            ["open_interest_base", "open_interest_quote"],
            timedelta(minutes=OI_TOLERANCE_MINUTES),
        ).sort("open_time")
        n = OI_CHANGE_BARS
        exprs = {
            "oi_base_change_24": (
                pl.col("open_interest_base") / pl.col("open_interest_base").shift(n)
            ).log(),
            "oi_quote_change_24": (
                pl.col("open_interest_quote") / pl.col("open_interest_quote").shift(n)
            ).log(),
        }
        out = out.with_columns([exprs[f.name].alias(f.name) for f in oi_feats]).drop(
            "open_interest_base", "open_interest_quote"
        )
    fund_feats = [f for f in resolved if f.kind == "funding"]
    if fund_feats:
        if inputs.funding is None:
            raise FrameError(f"features {[f.ref for f in fund_feats]} need funding data")
        fr = inputs.funding.select("calc_time", "funding_rate", "funding_interval_hours").sort(
            "calc_time"
        )
        out = (
            out.sort("close_time")
            .join_asof(fr, left_on="close_time", right_on="calc_time", strategy="backward")
            .with_columns(
                funding_rate_last=pl.when(
                    pl.col("calc_time").is_not_null()
                    & (
                        pl.col("close_time") - pl.col("calc_time")
                        <= pl.duration(hours=pl.col("funding_interval_hours") + 1)
                    )
                )
                .then(pl.col("funding_rate"))
                .otherwise(None)
            )
            .drop("calc_time", "funding_rate", "funding_interval_hours")
        )
    if inputs.extra is not None:
        extra_cols = [c for c in inputs.extra.columns if c != "open_time"]
        clash = set(extra_cols) & set(out.columns)
        if clash:
            raise FrameError(f"extra columns clash with features: {sorted(clash)}")
        out = out.join(inputs.extra, on="open_time", how="left")
    return out.sort("open_time")


# --------------------------------------------------------------------------------- labels
def add_forward_labels(
    frame: pl.DataFrame, timeframe: str, label: LabelSpec, horizons: list[int]
) -> tuple[pl.DataFrame, dict[int, str]]:
    """Append forward labels computed strictly from bars after ``t`` (grid frame required)."""
    if label.kind not in LABEL_KINDS:
        raise FrameError(f"unknown label kind {label.kind!r}; expected one of {LABEL_KINDS}")
    ann = math.sqrt(bars_per_year(timeframe))
    c = pl.col("close")
    r = (c / c.shift(1)).log()
    cols: dict[int, str] = {}
    exprs: list[pl.Expr] = []
    for h in horizons:
        name = label.column(h)
        cols[h] = name
        fwd_ret = (c.shift(-h) / c).log()
        if label.kind == "log_return":
            exprs.append(fwd_ret.alias(name))
        elif label.kind == "abs_log_return":
            exprs.append(fwd_ret.abs().alias(name))
        else:
            if h < 2:
                raise FrameError("realized-vol labels need horizon >= 2")
            fwd_rv = r.rolling_std(h, min_samples=h, ddof=1).shift(-h) * ann
            if label.kind == "realized_vol":
                exprs.append(fwd_rv.alias(name))
            else:
                trail_rv = r.rolling_std(h, min_samples=h, ddof=1) * ann
                exprs.append(
                    pl.when((fwd_rv > 0) & (trail_rv > 0))
                    .then((fwd_rv / trail_rv).log())
                    .otherwise(None)
                    .alias(name)
                )
    out = frame.sort("open_time").with_columns(exprs)
    return out.with_columns([pl.col(n).fill_nan(None) for n in cols.values()]), cols


def build_analysis_frame(
    inputs: MarketInputs,
    feature_refs: list[str],
    label_definition: str,
    horizons: list[int],
    *,
    start: datetime | None = None,
    end: datetime | None = None,
) -> AnalysisFrame:
    """Point-in-time analysis frame restricted to ``start <= open_time < end``.

    Missing candles are dropped *after* features and labels are computed on the grid (so no
    window ever spans a gap silently)."""
    label = parse_label(label_definition)
    inp = inputs.truncated(end)
    feats = build_feature_frame(inp, feature_refs)
    frame, cols = add_forward_labels(feats, inp.timeframe, label, sorted(set(horizons)))
    frame = frame.filter(~pl.col("is_missing"))
    if start is not None:
        frame = frame.filter(pl.col("open_time") >= ensure_utc(start))
    if end is not None:
        frame = frame.filter(pl.col("open_time") < ensure_utc(end))
    resolved = tuple(resolve_feature(r) for r in feature_refs)
    return AnalysisFrame(
        frame,
        inp.timeframe,
        tuple(f.name for f in resolved),
        label,
        cols,
        resolved,
    )


def frame_summary(af: AnalysisFrame) -> dict[str, Any]:
    f = af.frame
    return {
        "rows": f.height,
        "start": None if f.height == 0 else f["open_time"].min(),
        "end": None if f.height == 0 else f["open_time"].max(),
        "null_counts": {c: int(f[c].null_count()) for c in af.feature_columns},
    }

"""Point-in-time regime features (Engine 04, module 1: Feature Normalization).

Every value at bar ``t`` uses only information available at that bar's ``close_time``:

* base-timeframe candle metrics from :func:`quantlab.market.metrics.compute_metrics` (windows
  end at and include bar ``t``; a missing bar is null and every window touching it is null);
* the **last closed** context-timeframe bar (e.g. 4h for a 1h base), joined as-of with
  ``context.close_time <= base.close_time`` - an in-progress 4h bar is never used;
* trailing percentiles / z-scores whose windows end at ``t`` (percentiles compare the current
  value with the *previous* ``L`` values only);
* funding rates known at ``calc_time <= close_time``, open-interest observations with
  ``observed_at <= close_time``, order-book depth observations with ``observed_at <= close_time``.

Missing inputs are never guessed: a feature whose inputs are missing or stale is null and is
reported with status ``unavailable``. Rows before :attr:`FeatureConfig.warmup_bars` (counted from
the first bar of the input frame) are flagged ``in_warmup`` and classified ``unknown``.

Normalised scores are designed to be roughly standard-normal under a driftless random walk, so
rule thresholds have a statistical meaning (see ``docs/engines/engine04_market_regime.md``):

* ``sigma_bar_t = realized_vol_168_t / sqrt(B)`` - per-bar std of log returns over the last week.
* ``trend_score = ln(c_t / sma_n_t) / (sigma_bar_t * sqrt(n / 3))``. For a random walk the
  deviation of the price from its ``n``-bar mean has std ``~ sigma * sqrt(n / 3)``.
* ``momentum_score_24 = ln(c_t / c_{t-24}) / (sigma_bar_t * sqrt(24))``.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import Any

import numpy as np
import polars as pl
import psycopg
from psycopg.types.json import Jsonb

from quantlab.common import contract_store
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import interval_delta, interval_ms
from quantlab.contracts import from_payload
from quantlab.contracts.generated.feature_definition_schema import FeatureDefinition
from quantlab.market.candles import UTC_US, resample_candles
from quantlab.market.features import FeatureSpec
from quantlab.market.instruments import bars_per_year
from quantlab.market.metrics import compute_metrics

PRODUCER = "engine04.regime.features"
PRODUCER_VERSION = "1.0.0"
CODE_REF = "quantlab.regime.features:build_features"

DEFAULT_CONTEXT: dict[str, str] = {"1h": "4h", "4h": "1d", "15m": "1h", "5m": "1h"}


@dataclass(frozen=True)
class FeatureConfig:
    """Window lengths in bars of the base (or context) timeframe. Defaults target 1h bars."""

    sigma_window: int = 168  # realized_vol_168 (market feature) -> per-bar sigma
    trend_sma_base: int = 200  # sma_200 on the base timeframe (~8 days of 1h bars)
    trend_sma_ctx: int = 50  # sma_50 on the context timeframe (~8 days of 4h bars)
    momentum_bars: int = 24
    vol_window: int = 72  # realized_vol_72 (3 days) - the volatility level being ranked
    vol_lookback: int = 2160  # trailing 90 days of 1h bars for the percentile / z-score
    min_valid_fraction: float = 0.9  # of the trailing window (gaps do not blank 90 days)
    liquidity_lookback: int = 720  # trailing 30 days of depth observations (one per bar)
    liquidity_min_valid_fraction: float = 0.5
    liquidity_max_age_bars: int = 1  # book observation must be within one bar of close_time
    funding_lookback: int = 90  # previous 90 funding events (30 days at 8h)
    funding_min_samples: int = 60
    funding_max_age_hours: int = 9  # one 8h interval + 1h tolerance, else unavailable
    oi_change_hours: int = 24
    oi_max_age_minutes: int = 15  # 5-minute series; 3 missed observations -> unavailable

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def warmup_bars(self, timeframe: str, context_timeframe: str) -> int:
        """Bars from the start of the frame before every core feature can exist."""
        ratio = interval_ms(context_timeframe) // interval_ms(timeframe)
        ctx = (max(self.trend_sma_ctx, self.sigma_window + 1) + 1) * ratio
        return max(
            self.vol_window + 1 + self.vol_lookback,
            self.trend_sma_base,
            self.sigma_window + 1,
            self.momentum_bars + 1,
            ctx,
        )


# Columns produced by build_features (besides open_time, close_time, close, is_missing, ...).
TREND_BASE = "trend_score_base"
TREND_CTX = "trend_score_ctx"
MOMENTUM = "momentum_score_24"
RV = "rv_72"
RV_PCTILE = "rv_pctile"
RV_Z = "rv_zscore"
DEPTH = "depth_1pct_quote"
DEPTH_PCTILE = "depth_pctile"
FUNDING = "funding_rate"
FUNDING_Z = "funding_rate_zscore"
OI_CHANGE = "open_interest_change_pct"

CORE_FEATURES: tuple[str, ...] = (TREND_BASE, TREND_CTX, MOMENTUM, RV, RV_PCTILE, RV_Z)
OPTIONAL_FEATURES: tuple[str, ...] = (DEPTH, DEPTH_PCTILE, FUNDING, FUNDING_Z, OI_CHANGE)
FEATURE_COLUMNS: tuple[str, ...] = CORE_FEATURES + OPTIONAL_FEATURES


def _spec(  # noqa: PLR0917
    name: str, desc: str, formula: str, inputs: tuple[str, ...], unit: str, lb: int
) -> FeatureSpec:
    return FeatureSpec(f"regime_{name}", 1, desc, formula, inputs, unit, lb, CODE_REF)


_C = FeatureConfig()
REGIME_FEATURES: dict[str, FeatureSpec] = {
    TREND_BASE: _spec(
        TREND_BASE,
        "Vol-normalised distance of close from its 200-bar SMA (base timeframe).",
        "ln(c_t / sma_200_t) / (sigma_bar_t * sqrt(200/3)); "
        "sigma_bar_t = realized_vol_168_t / sqrt(B)",
        ("close",),
        "sd",
        _C.trend_sma_base,
    ),
    TREND_CTX: _spec(
        TREND_CTX,
        "Vol-normalised distance of the last CLOSED context bar (4h for 1h) from its 50-bar SMA.",
        "ln(C_k / sma_50_k) / (sigma_ctx_k * sqrt(50/3)) on context bar k with "
        "close_time_k <= close_time_t; sigma_ctx = realized_vol_168(ctx) / sqrt(B_ctx)",
        ("close",),
        "sd",
        (_C.sigma_window + 2) * 4,
    ),
    MOMENTUM: _spec(
        MOMENTUM,
        "Vol-normalised 24-bar log return (momentum).",
        "ln(1 + roc_24_t) / (sigma_bar_t * sqrt(24))",
        ("close",),
        "sd",
        _C.sigma_window + 1,
    ),
    RV: _spec(
        RV,
        "Annualised realized volatility over 72 bars (= market realized_vol_72@1).",
        "sqrt(B) * std_{ddof=1}(r_(t-71) .. r_t)",
        ("close",),
        "annualized_ratio",
        _C.vol_window + 1,
    ),
    RV_PCTILE: _spec(
        RV_PCTILE,
        "Percentile of rv_72_t among the previous 2160 values (past only; >= 90% of the "
        "window must be non-null).",
        "#{k in 1..2160: rv_(t-k) valid and <= rv_t} / #{k in 1..2160: rv_(t-k) valid}",
        ("close",),
        "fraction",
        _C.vol_window + 1 + _C.vol_lookback,
    ),
    RV_Z: _spec(
        RV_Z,
        "Trailing z-score of ln(rv_72) over the 2160 bars ending at t (>= 90% non-null).",
        "(ln rv_t - mean(ln rv_(t-2159..t))) / std_{ddof=1}(ln rv_(t-2159..t))",
        ("close",),
        "zscore",
        _C.vol_window + _C.vol_lookback,
    ),
    DEPTH: _spec(
        DEPTH,
        "Bid + ask quote notional within 1% of price from the latest USD-M bookDepth "
        "observation at or before close_time (max age 1 bar); null if unavailable.",
        "notional(-1%) + notional(+1%)",
        ("bookDepth",),
        "quote",
        0,
    ),
    DEPTH_PCTILE: _spec(
        DEPTH_PCTILE,
        "Percentile of depth_1pct_quote among the previous 720 bar values (>= 50% non-null).",
        "#{k in 1..720: d_(t-k) valid and <= d_t} / #{k in 1..720: d_(t-k) valid}",
        ("bookDepth",),
        "fraction",
        _C.liquidity_lookback + 1,
    ),
    FUNDING: _spec(
        FUNDING,
        "Latest settled funding rate with calc_time <= close_time (max age 9h).",
        "funding_rate of last event with calc_time <= close_time_t",
        ("funding_rates",),
        "fraction_per_interval",
        0,
    ),
    FUNDING_Z: _spec(
        FUNDING_Z,
        "Z-score of the latest funding rate vs the previous 90 funding events (ddof=1).",
        "(f_i - mean(f_(i-90)..f_(i-1))) / std(f_(i-90)..f_(i-1)), i = last event known at t",
        ("funding_rates",),
        "zscore",
        0,
    ),
    OI_CHANGE: _spec(
        OI_CHANGE,
        "Percent change of open interest (base units) over 24h, both observations at most "
        "15 minutes older than their reference times.",
        "100 * (OI(close_time_t) / OI(close_time_t - 24h) - 1)",
        ("open_interest",),
        "pct",
        0,
    ),
}

FEATURE_UNITS: dict[str, str] = {k: v.unit for k, v in REGIME_FEATURES.items()}


def feature_ref(column: str) -> str:
    return REGIME_FEATURES[column].ref


# -- numeric helpers ---------------------------------------------------------------------------
def trailing_percentile(
    x: np.ndarray, lookback: int, min_valid: int, chunk: int = 2048
) -> np.ndarray:
    """Fraction of the valid values among the previous ``lookback`` that are ``<=`` the current.

    Strictly past values (window ``t-lookback .. t-1``); NaN when the current value is NaN, when
    fewer than ``lookback`` previous rows exist, or fewer than ``min_valid`` of them are finite.
    """
    n = x.size
    out = np.full(n, np.nan)
    if n <= lookback:
        return out
    windows = np.lib.stride_tricks.sliding_window_view(x[:-1], lookback)
    for s in range(0, windows.shape[0], chunk):
        w = windows[s : s + chunk]
        cur = x[lookback + s : lookback + s + w.shape[0]]
        finite = np.isfinite(w)
        valid = finite.sum(axis=1)
        with np.errstate(invalid="ignore"):
            le = ((w <= cur[:, None]) & finite).sum(axis=1)
            frac = le / np.maximum(valid, 1)
        ok = np.isfinite(cur) & (valid >= min_valid)
        out[lookback + s : lookback + s + w.shape[0]] = np.where(ok, frac, np.nan)
    return out


def rolling_zscore(col: pl.Expr, window: int, min_samples: int) -> pl.Expr:
    """Z-score of the current value within the trailing ``window`` values ending at ``t``."""
    mean = col.rolling_mean(window, min_samples=min_samples)
    std = col.rolling_std(window, min_samples=min_samples, ddof=1)
    return pl.when(std > 0).then((col - mean) / std).otherwise(None)


def _np(frame: pl.DataFrame, col: str) -> np.ndarray:
    return frame[col].cast(pl.Float64).fill_null(np.nan).to_numpy()


# -- feature construction ----------------------------------------------------------------------
def _context_scores(
    candles: pl.DataFrame,
    timeframe: str,
    context: pl.DataFrame | None,
    context_timeframe: str,
    cfg: FeatureConfig,
) -> pl.DataFrame:
    if context is None:
        context = resample_candles(candles, timeframe, context_timeframe)
    if context.height == 0:
        return pl.DataFrame(schema={"ctx_close_time": UTC_US, TREND_CTX: pl.Float64})
    m = compute_metrics(context, context_timeframe)
    sma = f"sma_{cfg.trend_sma_ctx}"
    rv = f"realized_vol_{cfg.sigma_window}"
    if sma not in m.columns or rv not in m.columns:
        raise ValueError(f"market metrics lack {sma}/{rv}; adjust FeatureConfig")
    sigma = pl.col(rv) / math.sqrt(bars_per_year(context_timeframe))
    return m.select(
        pl.col("close_time").alias("ctx_close_time"),
        (
            (pl.col("close") / pl.col(sma)).log() / (sigma * math.sqrt(cfg.trend_sma_ctx / 3.0))
        ).alias(TREND_CTX),
    ).sort("ctx_close_time")


def _funding_features(
    grid: pl.DataFrame, funding: pl.DataFrame | None, cfg: FeatureConfig
) -> pl.DataFrame:
    if funding is None or funding.height == 0:
        return grid.with_columns(
            pl.lit(None, pl.Float64).alias(FUNDING), pl.lit(None, pl.Float64).alias(FUNDING_Z)
        )
    f = funding.select("calc_time", pl.col("funding_rate").cast(pl.Float64)).sort("calc_time")
    prev = pl.col("funding_rate").shift(1)
    mean = prev.rolling_mean(cfg.funding_lookback, min_samples=cfg.funding_min_samples)
    std = prev.rolling_std(cfg.funding_lookback, min_samples=cfg.funding_min_samples, ddof=1)
    f = f.with_columns(
        pl.when(std > 0)
        .then((pl.col("funding_rate") - mean) / std)
        .otherwise(None)
        .alias(FUNDING_Z)
    )
    joined = grid.sort("close_time").join_asof(
        f.rename({"funding_rate": FUNDING}),
        left_on="close_time",
        right_on="calc_time",
        strategy="backward",
        tolerance=timedelta(hours=cfg.funding_max_age_hours),
    )
    return joined.drop("calc_time")


def _oi_features(grid: pl.DataFrame, oi: pl.DataFrame | None, cfg: FeatureConfig) -> pl.DataFrame:
    if oi is None or oi.height == 0:
        return grid.with_columns(pl.lit(None, pl.Float64).alias(OI_CHANGE))
    o = oi.select("observed_at", pl.col("open_interest_base").cast(pl.Float64).alias("_oi"))
    o = o.sort("observed_at")
    tol = timedelta(minutes=cfg.oi_max_age_minutes)
    g = grid.sort("close_time").with_columns(
        (pl.col("close_time") - timedelta(hours=cfg.oi_change_hours)).alias("_ref_time")
    )
    g = g.join_asof(
        o, left_on="close_time", right_on="observed_at", strategy="backward", tolerance=tol
    )
    g = g.drop("observed_at").rename({"_oi": "_oi_now"})
    g = g.sort("_ref_time").join_asof(
        o, left_on="_ref_time", right_on="observed_at", strategy="backward", tolerance=tol
    )
    g = g.drop("observed_at").rename({"_oi": "_oi_prev"}).sort("close_time")
    return g.with_columns(
        pl.when(pl.col("_oi_prev") > 0)
        .then((pl.col("_oi_now") / pl.col("_oi_prev") - 1) * 100)
        .otherwise(None)
        .alias(OI_CHANGE)
    ).drop("_ref_time", "_oi_now", "_oi_prev")


def _liquidity_features(
    grid: pl.DataFrame, book: pl.DataFrame | None, timeframe: str, cfg: FeatureConfig
) -> pl.DataFrame:
    """``book``: output of :func:`quantlab.market.orderbook.book_depth_metrics` (observed_at,
    notional_m1pct, notional_p1pct, ...)."""
    if book is None or book.height == 0:
        return grid.with_columns(
            pl.lit(None, pl.Float64).alias(DEPTH), pl.lit(None, pl.Float64).alias(DEPTH_PCTILE)
        )
    b = book.select(
        "observed_at",
        (pl.col("notional_m1pct") + pl.col("notional_p1pct")).cast(pl.Float64).alias(DEPTH),
    ).sort("observed_at")
    g = grid.sort("close_time").join_asof(
        b,
        left_on="close_time",
        right_on="observed_at",
        strategy="backward",
        tolerance=interval_delta(timeframe) * cfg.liquidity_max_age_bars,
    )
    g = g.drop("observed_at").with_columns(pl.col(DEPTH).fill_nan(None))
    min_valid = math.ceil(cfg.liquidity_lookback * cfg.liquidity_min_valid_fraction)
    pct = trailing_percentile(_np(g, DEPTH), cfg.liquidity_lookback, min_valid)
    return g.with_columns(pl.Series(DEPTH_PCTILE, pct, dtype=pl.Float64, nan_to_null=True))


def build_features(
    candles: pl.DataFrame,
    timeframe: str = "1h",
    *,
    context: pl.DataFrame | None = None,
    context_timeframe: str | None = None,
    funding: pl.DataFrame | None = None,
    open_interest: pl.DataFrame | None = None,
    book_depth: pl.DataFrame | None = None,
    config: FeatureConfig | None = None,
) -> pl.DataFrame:
    """Point-in-time regime features, one row per base-grid bar (missing bars kept as nulls).

    Inputs are canonical Engine 01 frames: ``candles`` (closed candles of ``timeframe``),
    optional native ``context`` candles of ``context_timeframe`` (default: 4h for 1h; if
    absent they are resampled from ``candles``, complete groups only), ``funding``
    (``calc_time``, ``funding_rate``), ``open_interest`` (``observed_at``,
    ``open_interest_base``) and ``book_depth`` (``book_depth_metrics`` output).

    Output columns: ``open_time``, ``close_time``, ``close``, ``is_missing``, ``bar_index``,
    ``in_warmup``, ``ctx_close_time`` and :data:`FEATURE_COLUMNS` (Float64, null = unavailable).
    """
    cfg = config or FeatureConfig()
    ctx_tf = context_timeframe or DEFAULT_CONTEXT.get(timeframe)
    if ctx_tf is None:
        raise ValueError(f"no default context timeframe for {timeframe}")
    if interval_ms(ctx_tf) <= interval_ms(timeframe) or interval_ms(ctx_tf) % interval_ms(
        timeframe
    ):
        raise ValueError(f"context timeframe {ctx_tf} must be a multiple of {timeframe}")
    m = compute_metrics(candles, timeframe, include_missing_rows=True)
    schema_cols = [
        "open_time",
        "close_time",
        "close",
        "is_missing",
        "bar_index",
        "in_warmup",
        "ctx_close_time",
        *FEATURE_COLUMNS,
    ]
    if m.height == 0:
        return pl.DataFrame(
            schema={
                "open_time": UTC_US,
                "close_time": UTC_US,
                "close": pl.Float64,
                "is_missing": pl.Boolean,
                "bar_index": pl.Int64,
                "in_warmup": pl.Boolean,
                "ctx_close_time": UTC_US,
                **{c: pl.Float64 for c in FEATURE_COLUMNS},
            }
        )
    sma = f"sma_{cfg.trend_sma_base}"
    rv_sigma = f"realized_vol_{cfg.sigma_window}"
    rv = f"realized_vol_{cfg.vol_window}"
    roc = f"roc_{cfg.momentum_bars}"
    for col in (sma, rv_sigma, rv, roc):
        if col not in m.columns:
            raise ValueError(f"market metrics lack {col}; adjust FeatureConfig")
    sigma = pl.col(rv_sigma) / math.sqrt(bars_per_year(timeframe))
    warmup = cfg.warmup_bars(timeframe, ctx_tf)
    g = m.select(
        "open_time",
        "close_time",
        "close",
        "is_missing",
        pl.int_range(pl.len(), dtype=pl.Int64).alias("bar_index"),
        (
            (pl.col("close") / pl.col(sma)).log() / (sigma * math.sqrt(cfg.trend_sma_base / 3.0))
        ).alias(TREND_BASE),
        ((1 + pl.col(roc)).log() / (sigma * math.sqrt(cfg.momentum_bars))).alias(MOMENTUM),
        pl.col(rv).alias(RV),
    ).with_columns(in_warmup=pl.col("bar_index") < warmup)

    ctx = _context_scores(candles, timeframe, context, ctx_tf, cfg)
    g = g.sort("close_time").join_asof(
        ctx,
        left_on="close_time",
        right_on="ctx_close_time",
        strategy="backward",
        tolerance=interval_delta(ctx_tf),
    )
    min_valid = math.ceil(cfg.vol_lookback * cfg.min_valid_fraction)
    pct = trailing_percentile(_np(g, RV), cfg.vol_lookback, min_valid)
    g = g.with_columns(
        pl.Series(RV_PCTILE, pct, dtype=pl.Float64, nan_to_null=True),
        rolling_zscore(pl.col(RV).log(), cfg.vol_lookback, min_valid).alias(RV_Z),
    )
    g = _liquidity_features(g, book_depth, timeframe, cfg)
    g = _funding_features(g, funding, cfg)
    g = _oi_features(g, open_interest, cfg)
    return g.sort("open_time").select(
        *schema_cols[:7],
        *[
            # a missing bar has no closed candle: no feature row is produced for it
            pl.when(pl.col(c).cast(pl.Float64).is_finite() & ~pl.col("is_missing"))
            .then(pl.col(c).cast(pl.Float64))
            .alias(c)
            for c in FEATURE_COLUMNS
        ],
    )


# -- registry ----------------------------------------------------------------------------------
class FeatureVersionConflictError(RuntimeError):
    pass


_SEMANTIC = ("description", "formula", "inputs", "unit", "lookback_bars", "code_ref")


def register_regime_features(conn: psycopg.Connection[Any]) -> list[str]:
    """Register regime feature definitions (idempotent; conflicting re-definition raises)."""
    added: list[str] = []
    for spec in REGIME_FEATURES.values():
        existing = contract_store.get(conn, FeatureDefinition, spec.ref)
        body = spec.payload()
        if existing is not None:
            old = existing.model_dump(mode="json")
            diff = [k for k in _SEMANTIC if old.get(k) != body.get(k)]
            if diff:
                raise FeatureVersionConflictError(f"{spec.ref} differs in {diff}; bump version")
            continue
        model = from_payload(
            FeatureDefinition, {**body, "provenance": provenance(PRODUCER, PRODUCER_VERSION)}
        )
        contract_store.publish(conn, model)
        conn.execute(
            """INSERT INTO feature_definitions (name, version, payload) VALUES (%s, %s, %s)
               ON CONFLICT (name, version) DO NOTHING""",
            (spec.name, spec.version, Jsonb(model.model_dump(mode="json"))),
        )
        added.append(spec.ref)
    return added

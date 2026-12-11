"""Strategy feature engineering on closed bars (``FeatureDefinition`` ``strat_*@1``).

The **base frame** has one row per closed base-timeframe bar:

* candle columns ``open_time, close_time, open, high, low, close, volume, quote_volume``;
* every Engine 01 metric from :func:`quantlab.market.metrics.compute_metrics` (``atr_14``,
  ``realized_vol_168``, ``ema_20``, ...), refs ``<name>@1``;
* **context** (e.g. 4h) columns ``ctx_close``, ``ctx_close_time`` taken from the **last context
  bar whose close_time <= the base bar's close_time** (``join_asof`` backward) - never a
  context bar that is still open;
* ``regime_label`` (Engine 04 label of the same closed bar, joined on ``close_time``; null when
  unavailable).

Parametrised strategy features (windows are strategy parameters) are computed by helper
functions below and documented in :data:`STRATEGY_FEATURES`. All are causal: the value at row
``t`` uses rows ``<= t`` (Donchian channels use the *previous* ``n`` bars, excluding ``t``).
Bars missing from the grid are null, and windows touching them are null (never filled).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import polars as pl
import psycopg
from psycopg.types.json import Jsonb

from quantlab.common import contract_store
from quantlab.common.provenance import provenance
from quantlab.contracts import from_payload
from quantlab.contracts.generated.feature_definition_schema import FeatureDefinition
from quantlab.market.metrics import compute_metrics, seeded_recursive_mean, to_grid

PRODUCER = "engine05.strategy.features"
PRODUCER_VERSION = "1.0.0"
CODE_REF = "quantlab.strategy.features"


@dataclass(frozen=True)
class StrategyFeatureSpec:
    name: str
    version: int
    description: str
    formula: str
    inputs: tuple[str, ...]
    unit: str
    code_ref: str

    @property
    def ref(self) -> str:
        return f"{self.name}@{self.version}"

    def payload(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0.0",
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "formula": self.formula,
            "inputs": list(self.inputs),
            "unit": self.unit,
            "lookback_bars": None,  # window is a strategy parameter
            "uses_only_closed_bars": True,
            "code_ref": self.code_ref,
        }


STRATEGY_FEATURES: tuple[StrategyFeatureSpec, ...] = (
    StrategyFeatureSpec(
        "strat_ema",
        1,
        "Exponential moving average of close over n bars (n = strategy parameter); same "
        "recursion and seeding as Engine 01 ema_n@1 (restarts after a gap).",
        "m_t = m_{t-1} + 2/(n+1) * (c_t - m_{t-1}); seed = mean(c over first n bars of segment)",
        ("close",),
        "quote_price",
        f"{CODE_REF}:ema",
    ),
    StrategyFeatureSpec(
        "strat_roc",
        1,
        "Rate of change of close over n bars.",
        "c_t / c_{t-n} - 1",
        ("close",),
        "ratio",
        f"{CODE_REF}:roc",
    ),
    StrategyFeatureSpec(
        "strat_ctx_trend",
        1,
        "Trend of the last CLOSED context-timeframe bar: +1 if its close > SMA(n) of context "
        "closes, -1 if below, 0 if equal, null during warm-up.",
        "sign(C_k - mean(C_{k-n+1..k})) for the last context bar k with close_time <= t",
        ("close",),
        "sign",
        f"{CODE_REF}:context_trend",
    ),
    StrategyFeatureSpec(
        "strat_bollinger_z",
        1,
        "Distance of close from its n-bar SMA in units of the n-bar sample standard deviation.",
        "(c_t - mean(c_{t-n+1..t})) / std(c_{t-n+1..t}, ddof=1)",
        ("close",),
        "zscore",
        f"{CODE_REF}:bollinger_z",
    ),
    StrategyFeatureSpec(
        "strat_donchian_high",
        1,
        "Highest high of the previous n bars (excludes the current bar).",
        "max(h_{t-n..t-1})",
        ("high",),
        "quote_price",
        f"{CODE_REF}:donchian",
    ),
    StrategyFeatureSpec(
        "strat_donchian_low",
        1,
        "Lowest low of the previous n bars (excludes the current bar).",
        "min(l_{t-n..t-1})",
        ("low",),
        "quote_price",
        f"{CODE_REF}:donchian",
    ),
    StrategyFeatureSpec(
        "strat_vol_target_exposure",
        1,
        "Volatility-targeted exposure: target annual volatility divided by realized_vol_168 "
        "(annualised, Engine 01), capped at max leverage.",
        "min(max_leverage, target_vol / realized_vol_168_t)",
        ("close",),
        "fraction_of_equity",
        f"{CODE_REF}:vol_target_exposure",
    ),
)


# ---- base frame --------------------------------------------------------------------------
def base_frame(
    candles: pl.DataFrame,
    timeframe: str,
    *,
    context: pl.DataFrame | None = None,
    context_timeframe: str | None = None,
    regime: pl.DataFrame | None = None,
) -> pl.DataFrame:
    """Base frame (see module docstring). Inputs are canonical Engine 01 candle frames;
    ``regime`` needs ``close_time`` and ``regime_label``."""
    cols = ["open_time", "close_time", "open", "high", "low", "close", "volume", "quote_volume"]
    c = candles.sort("open_time").select(cols)
    metrics = compute_metrics(candles, timeframe).drop("close_time", "close", "is_missing")
    frame = c.join(metrics, on="open_time", how="left")
    if context is not None and context.height:
        if context_timeframe is None:
            raise ValueError("context_timeframe required with context candles")
        ctx = to_grid(context.select(cols), context_timeframe).select(
            pl.col("close_time").alias("ctx_close_time"), pl.col("close").alias("ctx_close")
        )
        frame = frame.sort("close_time").join_asof(
            ctx.sort("ctx_close_time"),
            left_on="close_time",
            right_on="ctx_close_time",
            strategy="backward",
        )
    else:
        frame = frame.with_columns(
            pl.lit(None, dtype=pl.Datetime("us", "UTC")).alias("ctx_close_time"),
            pl.lit(None, dtype=pl.Float64).alias("ctx_close"),
        )
    if regime is not None and regime.height:
        reg = regime.select("close_time", pl.col("regime_label").cast(pl.String))
        frame = frame.join(reg, on="close_time", how="left")
    else:
        frame = frame.with_columns(pl.lit(None, dtype=pl.String).alias("regime_label"))
    return frame.sort("open_time")


# ---- parametrised features (all causal) ----------------------------------------------------
def _grid_values(frame: pl.DataFrame, column: str) -> np.ndarray:
    return frame[column].cast(pl.Float64).fill_null(np.nan).to_numpy()


def _segment_ids(frame: pl.DataFrame) -> np.ndarray:
    """Segment id per row: increments after every gap in the open_time grid."""
    t = frame["open_time"].cast(pl.Int64).to_numpy()
    if t.size < 2:
        return np.zeros(t.size, dtype=np.int64)
    d = np.diff(t)
    step = int(np.min(d)) if d.size else 0
    return np.concatenate([[0], np.cumsum(d != step)])


def ema(frame: pl.DataFrame, n: int) -> pl.Series:
    """``strat_ema@1``; restarts after gaps in the bar grid (like Engine 01)."""
    x = _grid_values(frame, "close")
    seg = _segment_ids(frame)
    out = np.full(x.shape, np.nan)
    for s in np.unique(seg):
        m = seg == s
        out[m] = seeded_recursive_mean(x[m], n, 2.0 / (n + 1))
    return pl.Series(out, dtype=pl.Float64, nan_to_null=True)


def _rolling(frame: pl.DataFrame, expr: pl.Expr) -> pl.Series:
    seg = pl.Series("__seg", _segment_ids(frame))
    return frame.with_columns(seg).select(expr.over("__seg")).to_series()


def roc(frame: pl.DataFrame, n: int) -> pl.Series:
    c = pl.col("close")
    return _rolling(frame, c / c.shift(n) - 1)


def bollinger_z(frame: pl.DataFrame, n: int) -> pl.Series:
    c = pl.col("close")
    mean = c.rolling_mean(n, min_samples=n)
    sd = c.rolling_std(n, min_samples=n, ddof=1)
    return _rolling(frame, pl.when(sd > 0).then((c - mean) / sd).otherwise(None))


def donchian(frame: pl.DataFrame, n: int) -> tuple[pl.Series, pl.Series]:
    hi = _rolling(frame, pl.col("high").shift(1).rolling_max(n, min_samples=n))
    lo = _rolling(frame, pl.col("low").shift(1).rolling_min(n, min_samples=n))
    return hi, lo


def context_trend(context: pl.DataFrame, context_timeframe: str, n: int) -> pl.DataFrame:
    """``strat_ctx_trend@1`` on the context grid: ``ctx_close_time``, ``ctx_trend``."""
    g = to_grid(context, context_timeframe)
    sma = pl.col("close").rolling_mean(n, min_samples=n)
    return g.select(
        pl.col("close_time").alias("ctx_close_time"),
        pl.when(pl.col("close").is_null() | sma.is_null())
        .then(None)
        .otherwise((pl.col("close") - sma).sign())
        .cast(pl.Float64)
        .alias("ctx_trend"),
    )


def attach_context_trend(
    frame: pl.DataFrame, context: pl.DataFrame | None, context_timeframe: str | None, n: int
) -> pl.DataFrame:
    """Add ``ctx_trend`` of the last closed context bar to each base row (null if no context)."""
    if context is None or context_timeframe is None or context.height == 0:
        return frame.with_columns(pl.lit(None, dtype=pl.Float64).alias("ctx_trend"))
    ct = context_trend(context, context_timeframe, n)
    return frame.join(ct, on="ctx_close_time", how="left")


def vol_target_exposure(
    frame: pl.DataFrame, target_vol: float, max_leverage: float, column: str = "realized_vol_168"
) -> pl.Series:
    rv = pl.col(column)
    expr = pl.when(rv > 0).then(pl.min_horizontal(pl.lit(max_leverage), target_vol / rv))
    return frame.select(expr.otherwise(None).cast(pl.Float64)).to_series()


# ---- registration ------------------------------------------------------------------------
class FeatureVersionConflictError(RuntimeError):
    pass


def register_strategy_features(conn: psycopg.Connection[Any]) -> list[str]:
    """Register :data:`STRATEGY_FEATURES` (idempotent; conflicting redefinition raises)."""
    added: list[str] = []
    for spec in STRATEGY_FEATURES:
        body = spec.payload()
        existing = contract_store.get(conn, FeatureDefinition, spec.ref)
        if existing is not None:
            old = existing.model_dump(mode="json")
            diff = [
                k
                for k in ("description", "formula", "inputs", "unit", "code_ref")
                if old.get(k) != body.get(k)
            ]
            if diff:
                raise FeatureVersionConflictError(f"{spec.ref} differs in {diff}; bump the version")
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

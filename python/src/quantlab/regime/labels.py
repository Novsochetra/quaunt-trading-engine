"""Regime vocabulary (mirrors the ``MarketRegime`` contract enums) and shared label helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import polars as pl

from quantlab.common.hashing import sha256_json
from quantlab.regime.features import DEPTH_PCTILE, FEATURE_COLUMNS, FUNDING_Z, OI_CHANGE

UNKNOWN = "unknown"
REGIME_LABELS: tuple[str, ...] = (
    "bullish_low_vol",
    "bullish_high_vol",
    "bearish_low_vol",
    "bearish_high_vol",
    "sideways_low_vol",
    "sideways_high_vol",
    UNKNOWN,
)
TREND_STATES = ("bullish", "bearish", "neutral", UNKNOWN)
VOL_STATES = ("low", "normal", "high", UNKNOWN)
MOMENTUM_STATES = ("positive", "negative", "neutral", UNKNOWN)
LIQUIDITY_STATES = ("healthy", "thin", "stressed", "unavailable")
MODEL_TYPES = ("rule_based", "kmeans", "gmm", "hmm")

_TREND_PREFIX = {"bullish": "bullish", "bearish": "bearish", "neutral": "sideways"}


def combine_label(trend: str, vol_bucket: str) -> str:
    """Combined label from a trend state and a binary volatility bucket ('low'/'high')."""
    if trend not in _TREND_PREFIX or vol_bucket not in ("low", "high"):
        return UNKNOWN
    return f"{_TREND_PREFIX[trend]}_{vol_bucket}_vol"


@dataclass(frozen=True)
class ModelSpec:
    """Versioned identity of a regime model. ``params`` fully determine its output."""

    model_id: str
    model_version: str
    model_type: str
    params: dict[str, Any] = field(default_factory=dict)
    description: str = ""

    @property
    def params_hash(self) -> str:
        return sha256_json(self.params)

    def ref(self) -> dict[str, str]:
        return {
            "model_id": self.model_id,
            "model_version": self.model_version,
            "model_type": self.model_type,
        }


@dataclass(frozen=True)
class LiquidityThresholds:
    """Depth percentile (vs trailing 30 days) below which liquidity is thin / stressed."""

    thin: float = 0.20
    stressed: float = 0.05


def liquidity_states(features: pl.DataFrame, thr: LiquidityThresholds) -> np.ndarray:
    """Liquidity from order-book depth only; ``unavailable`` when no depth measurement exists."""
    p = features[DEPTH_PCTILE].cast(pl.Float64).fill_null(np.nan).to_numpy()
    out = np.full(p.size, "unavailable", dtype=object)
    ok = np.isfinite(p)
    out[ok & (p > thr.thin)] = "healthy"
    out[ok & (p <= thr.thin)] = "thin"
    out[ok & (p <= thr.stressed)] = "stressed"
    return out


def derivatives_columns(features: pl.DataFrame) -> list[pl.Expr]:
    """Derivatives positioning status. The values themselves are the feature columns
    ``funding_rate_zscore`` and ``open_interest_change_pct`` - measured independently and never
    collapsed into a long/short label."""
    return [
        pl.when(pl.col(FUNDING_Z).is_null() & pl.col(OI_CHANGE).is_null())
        .then(pl.lit("unavailable"))
        .otherwise(pl.lit("derived"))
        .alias("derivatives_status"),
    ]


OUTPUT_COLUMNS: tuple[str, ...] = (
    "open_time",
    "close_time",
    "is_missing",
    "in_warmup",
    "regime_label",
    "raw_label",
    "trend_state",
    "volatility_state",
    "momentum_state",
    "liquidity_state",
    "confidence",
    "confidence_calibrated",
    "derivatives_status",
)


def assemble(
    features: pl.DataFrame,
    *,
    label: np.ndarray,
    raw_label: np.ndarray,
    trend: np.ndarray,
    vol: np.ndarray,
    momentum: np.ndarray,
    confidence: np.ndarray,
    liquidity: LiquidityThresholds,
) -> pl.DataFrame:
    """Build the standard classification frame (see :data:`OUTPUT_COLUMNS` + feature columns)."""
    conf = np.where(label == UNKNOWN, np.nan, confidence.astype(float))
    out = features.with_columns(
        pl.Series("regime_label", label.tolist(), dtype=pl.String),
        pl.Series("raw_label", raw_label.tolist(), dtype=pl.String),
        pl.Series("trend_state", trend.tolist(), dtype=pl.String),
        pl.Series("volatility_state", vol.tolist(), dtype=pl.String),
        pl.Series("momentum_state", momentum.tolist(), dtype=pl.String),
        pl.Series(
            "liquidity_state", liquidity_states(features, liquidity).tolist(), dtype=pl.String
        ),
        pl.Series("confidence", conf, dtype=pl.Float64, nan_to_null=True),
        pl.lit(False).alias("confidence_calibrated"),
        *derivatives_columns(features),
    )
    return out.select(*OUTPUT_COLUMNS, "ctx_close_time", *FEATURE_COLUMNS)

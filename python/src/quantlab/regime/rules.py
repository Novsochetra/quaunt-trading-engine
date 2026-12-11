"""Rule-based baseline classifier (Engine 04, module 2) - the default regime model.

Transparent thresholds on the point-in-time scores of :mod:`quantlab.regime.features`; the
rationale of every threshold is documented on :class:`RuleConfig` and in the engine doc.
Switching is damped by two causal mechanisms (both measurable, both configurable):

1. **Hysteresis bands** (Schmitt trigger): a state is entered at the *enter* threshold and left
   only when the score crosses the (looser) *exit* threshold.
2. **Minimum dwell**: a new state must be observed on ``min_dwell`` consecutive closed bars
   before it is emitted (the previous state is held meanwhile).

Both only look at the current and past bars. Unknown inputs (warm-up, gaps) make the state
``unknown`` immediately and reset the state machines; the first known state after an unknown
stretch is emitted without dwell (there is no previous state to hold).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np
import polars as pl

from quantlab.regime.features import MOMENTUM, RV_PCTILE, TREND_BASE, TREND_CTX, FeatureConfig
from quantlab.regime.labels import UNKNOWN, LiquidityThresholds, ModelSpec, assemble, combine_label

MODEL_ID = "regime_rules"
MODEL_VERSION = "1.0.0"

UNK = -9  # integer code for unknown in the state machines


@dataclass(frozen=True)
class RuleConfig:
    """Thresholds (fixed a priori from the null-model meaning of the scores, not fitted).

    * ``trend_enter = 1.0``: trend scores are ~N(0, 1) for a driftless random walk, so a trend
      is declared only when price is >= 1 null-sd away from its mean on BOTH horizons (1h SMA200
      and last closed 4h SMA50; the weaker of the two agreeing scores is used).
    * ``trend_exit = 0.5``: half the entry level - the hysteresis band.
    * ``vol_high_enter/vol_low_enter = 0.70/0.30``: top / bottom ~30% of the trailing 90-day
      distribution of 3-day realized volatility; exits 10 pp inside (0.60 / 0.40).
    * ``vol_split = 0.5 +- 0.05``: binary low/high volatility bucket for the combined label
      (the six combined labels have no 'normal' volatility), with a 5 pp band.
    * ``momentum_enter = 0.5`` (exit 0.25): a 24-bar move of half a null-sd.
    * ``min_dwell = 3``: a new state must hold for 3 consecutive closed bars.
    """

    trend_enter: float = 1.0
    trend_exit: float = 0.5
    vol_high_enter: float = 0.70
    vol_high_exit: float = 0.60
    vol_low_enter: float = 0.30
    vol_low_exit: float = 0.40
    vol_split: float = 0.50
    vol_split_band: float = 0.05
    momentum_enter: float = 0.5
    momentum_exit: float = 0.25
    min_dwell: int = 3
    hysteresis: bool = True
    liquidity: LiquidityThresholds = field(default_factory=LiquidityThresholds)

    def __post_init__(self) -> None:
        if self.min_dwell < 1:
            raise ValueError("min_dwell must be >= 1 (1 = no dwell filter)")
        if not (0 < self.trend_exit <= self.trend_enter):
            raise ValueError("need 0 < trend_exit <= trend_enter")
        if not (0 < self.momentum_exit <= self.momentum_enter):
            raise ValueError("need 0 < momentum_exit <= momentum_enter")
        if not (
            self.vol_low_enter <= self.vol_low_exit <= self.vol_high_exit <= self.vol_high_enter
        ):
            raise ValueError(
                "need vol_low_enter <= vol_low_exit <= vol_high_exit <= vol_high_enter"
            )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def rule_model_spec(cfg: RuleConfig, feature_cfg: FeatureConfig) -> ModelSpec:
    """Default configs map to ``regime_rules@1.0.0``; any other config gets its own model id."""
    params = {"rules": cfg.to_dict(), "features": feature_cfg.to_dict()}
    default = cfg == RuleConfig() and feature_cfg == FeatureConfig()
    spec = ModelSpec(MODEL_ID, MODEL_VERSION, "rule_based", params, "rule-based baseline")
    if default:
        return spec
    return ModelSpec(
        f"{MODEL_ID}_custom_{spec.params_hash[:10]}",
        MODEL_VERSION,
        "rule_based",
        params,
        "rule-based (custom config)",
    )


# -- causal state machines ---------------------------------------------------------------------
def hysteresis_states(
    x: np.ndarray, up_enter: float, up_exit: float, down_enter: float, down_exit: float
) -> np.ndarray:
    """Three-state Schmitt trigger: +1 (up), 0 (middle), -1 (down), :data:`UNK` for NaN.

    Enter up at ``x >= up_enter``, stay up while ``x >= up_exit``; enter down at
    ``x <= down_enter``, stay down while ``x <= down_exit``. Causal (only past/current values).
    """
    out = np.empty(x.size, dtype=np.int64)
    prev = UNK
    for i, v in enumerate(x.tolist()):
        if not np.isfinite(v):
            s = UNK
        elif prev == 1:
            s = -1 if v <= down_enter else (1 if v >= up_exit else 0)
        elif prev == -1:
            s = 1 if v >= up_enter else (-1 if v <= down_exit else 0)
        else:
            s = 1 if v >= up_enter else (-1 if v <= down_enter else 0)
        out[i] = s
        prev = s
    return out


def binary_hysteresis(x: np.ndarray, split: float, band: float) -> np.ndarray:
    """+1 (high) / -1 (low) / :data:`UNK`; switches only when crossing ``split +- band``."""
    out = np.empty(x.size, dtype=np.int64)
    prev = UNK
    for i, v in enumerate(x.tolist()):
        if not np.isfinite(v):
            s = UNK
        elif prev == 1:
            s = -1 if v <= split - band else 1
        elif prev == -1:
            s = 1 if v >= split + band else -1
        else:
            s = 1 if v >= split else -1
        out[i] = s
        prev = s
    return out


def dwell_filter(codes: np.ndarray, min_dwell: int) -> np.ndarray:
    """Emit a new state only after it was observed on ``min_dwell`` consecutive bars.

    Unknown is emitted immediately; the first known state after unknown is emitted immediately.
    Works on any integer codes (:data:`UNK` = unknown). Causal.
    """
    out = np.empty(codes.size, dtype=np.int64)
    emitted = UNK
    cand = UNK
    run = 0
    for i, c in enumerate(codes.tolist()):
        if UNK in (c, emitted) or min_dwell <= 1:
            emitted, cand, run = c, UNK, 0
        elif c == emitted:
            cand, run = UNK, 0
        else:
            if c == cand:
                run += 1
            else:
                cand, run = c, 1
            if run >= min_dwell:
                emitted, cand, run = c, UNK, 0
        out[i] = emitted
    return out


def combined_trend_score(base: np.ndarray, ctx: np.ndarray) -> np.ndarray:
    """Weaker of two agreeing trend scores; 0 when the horizons disagree; NaN if either is NaN."""
    with np.errstate(invalid="ignore"):
        both_up = (base > 0) & (ctx > 0)
        both_down = (base < 0) & (ctx < 0)
        s = np.where(
            both_up, np.minimum(base, ctx), np.where(both_down, np.maximum(base, ctx), 0.0)
        )
    return np.where(np.isfinite(base) & np.isfinite(ctx), s, np.nan)


def _col(frame: pl.DataFrame, name: str) -> np.ndarray:
    return frame[name].cast(pl.Float64).fill_null(np.nan).to_numpy().copy()


_TREND = {1: "bullish", 0: "neutral", -1: "bearish", UNK: UNKNOWN}
_VOL = {1: "high", 0: "normal", -1: "low", UNK: UNKNOWN}
_MOM = {1: "positive", 0: "neutral", -1: "negative", UNK: UNKNOWN}
_BUCKET = {1: "high", -1: "low", UNK: UNKNOWN}


def _map(codes: np.ndarray, mapping: dict[int, str]) -> np.ndarray:
    return np.array([mapping[int(c)] for c in codes], dtype=object)


def _labels(trend: np.ndarray, bucket: np.ndarray) -> np.ndarray:
    return np.array([combine_label(t, b) for t, b in zip(trend, bucket, strict=True)], dtype=object)


def classify_rules(features: pl.DataFrame, cfg: RuleConfig | None = None) -> pl.DataFrame:
    """Classify every row of a :func:`~quantlab.regime.features.build_features` frame."""
    cfg = cfg or RuleConfig()
    unusable = (features["in_warmup"] | features["is_missing"]).to_numpy()

    def masked(name: str) -> np.ndarray:
        x = _col(features, name)
        x[unusable] = np.nan
        return x

    trend_s = combined_trend_score(masked(TREND_BASE), masked(TREND_CTX))
    vol_p = masked(RV_PCTILE)
    mom_s = masked(MOMENTUM)
    h = cfg.hysteresis
    te, tx = cfg.trend_enter, (cfg.trend_exit if h else cfg.trend_enter)
    me, mx = cfg.momentum_enter, (cfg.momentum_exit if h else cfg.momentum_enter)
    trend_raw = hysteresis_states(trend_s, te, tx, -te, -tx)
    mom_raw = hysteresis_states(mom_s, me, mx, -me, -mx)
    vol_raw = hysteresis_states(
        vol_p,
        cfg.vol_high_enter,
        cfg.vol_high_exit if h else cfg.vol_high_enter,
        cfg.vol_low_enter,
        cfg.vol_low_exit if h else cfg.vol_low_enter,
    )
    bucket_raw = binary_hysteresis(vol_p, cfg.vol_split, cfg.vol_split_band if h else 0.0)

    trend = _map(dwell_filter(trend_raw, cfg.min_dwell), _TREND)
    vol = _map(dwell_filter(vol_raw, cfg.min_dwell), _VOL)
    mom = _map(dwell_filter(mom_raw, cfg.min_dwell), _MOM)
    bucket = _map(dwell_filter(bucket_raw, cfg.min_dwell), _BUCKET)
    label = _labels(trend, bucket)
    raw_label = _labels(_map(trend_raw, _TREND), _map(bucket_raw, _BUCKET))
    confidence = rule_confidence(trend_s, vol_p, cfg)
    return assemble(
        features,
        label=label,
        raw_label=raw_label,
        trend=trend,
        vol=vol,
        momentum=mom,
        confidence=confidence,
        liquidity=cfg.liquidity,
    )


def rule_confidence(trend_score: np.ndarray, vol_pctile: np.ndarray, cfg: RuleConfig) -> np.ndarray:
    """Uncalibrated distance-to-threshold score in [0, 1] (NOT a probability).

    Per dimension: distance of the score to its nearest decision threshold, scaled by the
    hysteresis band width (trend) or half the percentile range (volatility bucket), clipped to
    1. The combined score is the minimum over trend and volatility bucket.
    """
    t_thr = np.array([cfg.trend_enter, cfg.trend_exit, -cfg.trend_exit, -cfg.trend_enter])
    t_scale = max(cfg.trend_enter - cfg.trend_exit, 0.25)
    v_thr = np.array([cfg.vol_split - cfg.vol_split_band, cfg.vol_split + cfg.vol_split_band])
    with np.errstate(invalid="ignore"):
        dt = np.abs(trend_score[:, None] - t_thr[None, :]).min(axis=1) / t_scale
        dv = np.abs(vol_pctile[:, None] - v_thr[None, :]).min(axis=1) / 0.25
        out: np.ndarray = np.clip(np.minimum(dt, dv), 0.0, 1.0)
    return out

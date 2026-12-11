"""Engine 04 - Market Regime: point-in-time regime classification.

Public API (used by Engines 05-07)::

    from quantlab.regime import build_features, classify, classify_candles, load_observations

    feats = build_features(candles_1h, "1h", context=candles_4h, funding=f, open_interest=oi)
    result = classify(feats, "rules")          # or "kmeans" | "gmm" | "hmm" (walk-forward)
    result.frame                               # one row per closed candle, see OUTPUT_COLUMNS
    stored = load_observations(conn, "binance:usdm_perp:BTCUSDT", "1h", "regime_rules")
    current = latest_regime(conn, "binance:usdm_perp:BTCUSDT", "1h")   # MarketRegime | None

The label of a row depends only on bars whose ``close_time <= close_time`` of that row
(``feature_timestamp``). ``unknown`` labels are expected (warm-up, gaps).
"""

from quantlab.regime.analysis import compare_models, evaluate, forward_stats
from quantlab.regime.classify import (
    DEFAULT_MODEL,
    MODEL_NAMES,
    ClassificationResult,
    classify,
    classify_candles,
    model_spec,
)
from quantlab.regime.data import RegimeInputs, load_inputs
from quantlab.regime.features import FEATURE_COLUMNS, FeatureConfig, build_features
from quantlab.regime.labels import OUTPUT_COLUMNS, REGIME_LABELS, UNKNOWN, ModelSpec
from quantlab.regime.rules import RuleConfig
from quantlab.regime.service import compute, run_classification
from quantlab.regime.statmodels import StatConfig, default_stat_config
from quantlab.regime.store import (
    RegimeConflictError,
    latest_regime,
    load_observations,
    load_transitions,
)
from quantlab.regime.transitions import detect_transitions, stability, transition_matrix

__all__ = [
    "DEFAULT_MODEL",
    "FEATURE_COLUMNS",
    "MODEL_NAMES",
    "OUTPUT_COLUMNS",
    "REGIME_LABELS",
    "UNKNOWN",
    "ClassificationResult",
    "FeatureConfig",
    "ModelSpec",
    "RegimeConflictError",
    "RegimeInputs",
    "RuleConfig",
    "StatConfig",
    "build_features",
    "classify",
    "classify_candles",
    "compare_models",
    "compute",
    "default_stat_config",
    "detect_transitions",
    "evaluate",
    "forward_stats",
    "latest_regime",
    "load_inputs",
    "load_observations",
    "load_transitions",
    "model_spec",
    "run_classification",
    "stability",
    "transition_matrix",
]

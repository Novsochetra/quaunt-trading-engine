"""Single entry point for all regime models (rules default, k-means, GMM, HMM)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import polars as pl

from quantlab.regime.features import FeatureConfig, build_features
from quantlab.regime.labels import ModelSpec
from quantlab.regime.rules import RuleConfig, classify_rules, rule_model_spec
from quantlab.regime.statmodels import (
    StatConfig,
    classify_statistical,
    default_stat_config,
    stat_model_spec,
)

MODEL_NAMES: tuple[str, ...] = ("rules", "kmeans", "gmm", "hmm")
DEFAULT_MODEL = "rules"


@dataclass(frozen=True)
class ClassificationResult:
    """``frame``: one row per closed candle (bars missing from the input grid are dropped)
    with columns :data:`quantlab.regime.labels.OUTPUT_COLUMNS`, ``close``, ``ctx_close_time``
    and the feature columns. ``close_time`` is the ``feature_timestamp``: the close time of the
    last bar whose data was used for that row."""

    frame: pl.DataFrame
    model: ModelSpec
    feature_config: FeatureConfig
    diagnostics: dict[str, Any] = field(default_factory=dict)


def model_spec(
    model: str,
    *,
    rule_config: RuleConfig | None = None,
    stat_config: StatConfig | None = None,
    feature_config: FeatureConfig | None = None,
) -> ModelSpec:
    fcfg = feature_config or FeatureConfig()
    if model == "rules":
        return rule_model_spec(rule_config or RuleConfig(), fcfg)
    if model in ("kmeans", "gmm", "hmm"):
        return stat_model_spec(stat_config or default_stat_config(model), fcfg)
    raise ValueError(f"unknown model {model!r}; expected one of {MODEL_NAMES}")


def classify(
    features: pl.DataFrame,
    model: str = DEFAULT_MODEL,
    *,
    rule_config: RuleConfig | None = None,
    stat_config: StatConfig | None = None,
    feature_config: FeatureConfig | None = None,
) -> ClassificationResult:
    """Classify a :func:`~quantlab.regime.features.build_features` frame with ``model``.

    ``feature_config`` must be the config the features were built with (it is part of the
    model identity). Labels at a row depend only on that row and earlier rows.
    """
    fcfg = feature_config or FeatureConfig()
    spec = model_spec(model, rule_config=rule_config, stat_config=stat_config, feature_config=fcfg)
    diagnostics: dict[str, Any] = {}
    if model == "rules":
        frame = classify_rules(features, rule_config or RuleConfig())
    else:
        cfg = stat_config or default_stat_config(model)
        if cfg.model_type != model:
            raise ValueError(f"stat_config is for {cfg.model_type}, not {model}")
        wf = classify_statistical(features, cfg)
        frame = wf.frame
        diagnostics["refits"] = wf.refits
    frame = frame.join(features.select("open_time", "close"), on="open_time", how="left")
    frame = frame.filter(~pl.col("is_missing")).with_columns(
        pl.lit(spec.model_id).alias("model_id"),
        pl.lit(spec.model_version).alias("model_version"),
        pl.lit(spec.model_type).alias("model_type"),
    )
    return ClassificationResult(frame, spec, fcfg, diagnostics)


def classify_candles(
    candles: pl.DataFrame,
    timeframe: str = "1h",
    model: str = DEFAULT_MODEL,
    *,
    context: pl.DataFrame | None = None,
    context_timeframe: str | None = None,
    funding: pl.DataFrame | None = None,
    open_interest: pl.DataFrame | None = None,
    book_depth: pl.DataFrame | None = None,
    feature_config: FeatureConfig | None = None,
    rule_config: RuleConfig | None = None,
    stat_config: StatConfig | None = None,
) -> ClassificationResult:
    """Convenience: :func:`build_features` + :func:`classify` on canonical Engine 01 frames."""
    fcfg = feature_config or FeatureConfig()
    feats = build_features(
        candles,
        timeframe,
        context=context,
        context_timeframe=context_timeframe,
        funding=funding,
        open_interest=open_interest,
        book_depth=book_depth,
        config=fcfg,
    )
    return classify(
        feats, model, rule_config=rule_config, stat_config=stat_config, feature_config=fcfg
    )

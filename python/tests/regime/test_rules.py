"""Rule-based baseline: thresholds, hysteresis, dwell, warm-up, confidence (SYNTHETIC data)."""

from __future__ import annotations

from datetime import timedelta

import numpy as np
import polars as pl
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from polars.testing import assert_frame_equal

from quantlab.regime import classify, stability
from quantlab.regime.features import FeatureConfig, build_features
from quantlab.regime.labels import (
    LIQUIDITY_STATES,
    MOMENTUM_STATES,
    REGIME_LABELS,
    TREND_STATES,
    VOL_STATES,
    combine_label,
)
from quantlab.regime.rules import (
    UNK,
    RuleConfig,
    binary_hysteresis,
    combined_trend_score,
    dwell_filter,
    hysteresis_states,
    rule_model_spec,
)
from tests.regime.synthetic import (
    FAST_FEATURES,
    T0,
    perturb_after,
    synthetic_book_depth,
    synthetic_candles,
)

N = 2500
CANDLES = synthetic_candles(N, seed=11)
FEATS = build_features(CANDLES, "1h", config=FAST_FEATURES)


def _rules(feats: pl.DataFrame = FEATS, cfg: RuleConfig | None = None) -> pl.DataFrame:
    return classify(feats, "rules", rule_config=cfg, feature_config=FAST_FEATURES).frame


def test_hysteresis_states_enter_exit() -> None:
    x = np.array([0.0, 0.9, 1.0, 0.7, 0.5, 0.49, -0.9, -1.0, -0.6, -0.4, np.nan, 0.7, 1.2])
    s = hysteresis_states(x, 1.0, 0.5, -1.0, -0.5)
    assert s.tolist() == [0, 0, 1, 1, 1, 0, 0, -1, -1, 0, UNK, 0, 1]


def test_binary_hysteresis_band() -> None:
    x = np.array([0.52, 0.47, 0.44, 0.54, 0.56, np.nan, 0.49])
    assert binary_hysteresis(x, 0.5, 0.05).tolist() == [1, 1, -1, -1, 1, UNK, -1]
    assert binary_hysteresis(x, 0.5, 0.0).tolist() == [1, -1, -1, 1, 1, UNK, -1]


def test_dwell_filter() -> None:
    c = np.array([0, 1, 1, 0, 1, 1, 1, 1, UNK, 2, 2, 0])
    assert dwell_filter(c, 3).tolist() == [0, 0, 0, 0, 0, 0, 1, 1, UNK, 2, 2, 2]
    assert dwell_filter(c, 1).tolist() == c.tolist()


@settings(max_examples=50, deadline=None)
@given(st.lists(st.sampled_from([0, 1, 2, UNK]), min_size=1, max_size=60), st.integers(1, 5))
def test_dwell_filter_properties(codes: list[int], d: int) -> None:
    arr = np.array(codes)
    out = dwell_filter(arr, d)
    assert ((arr == UNK) == (out == UNK)).all()  # unknown passes through immediately
    # causal: output prefix only depends on input prefix
    for k in range(1, len(codes)):
        assert dwell_filter(arr[:k], d).tolist() == out[:k].tolist()
    # every emitted switch between known states was preceded by d identical raw states
    for i in range(1, len(codes)):
        if out[i] != out[i - 1] and UNK not in (out[i], out[i - 1]):
            assert (arr[i - d + 1 : i + 1] == out[i]).all()


def test_combined_trend_score() -> None:
    b = np.array([2.0, 1.5, -2.0, 1.0, np.nan])
    c = np.array([1.2, -0.3, -1.1, 3.0, 1.0])
    out = combined_trend_score(b, c)
    assert out[:4].tolist() == [1.2, 0.0, -1.1, 1.0]
    assert np.isnan(out[4])


def test_labels_valid_and_warmup_unknown() -> None:
    f = _rules()
    assert set(f["regime_label"].unique()) <= set(REGIME_LABELS)
    assert set(f["trend_state"].unique()) <= set(TREND_STATES)
    assert set(f["volatility_state"].unique()) <= set(VOL_STATES)
    assert set(f["momentum_state"].unique()) <= set(MOMENTUM_STATES)
    assert set(f["liquidity_state"].unique()) <= set(LIQUIDITY_STATES)
    warm = f.filter(pl.col("in_warmup"))
    assert warm.height == FAST_FEATURES.warmup_bars("1h", "4h")
    assert (warm["regime_label"] == "unknown").all() and warm[
        "confidence"
    ].null_count() == warm.height
    after = f.filter(~pl.col("in_warmup"))
    assert (after["regime_label"] != "unknown").all()  # no gaps in this synthetic sample
    assert after.select(pl.col("regime_label").n_unique()).item() >= 4


def test_label_consistent_with_dimensions() -> None:
    f = _rules().filter(pl.col("regime_label") != "unknown")
    for r in f.sample(200, seed=1).iter_rows(named=True):
        bucket = "high" if r["regime_label"].endswith("_high_vol") else "low"
        assert combine_label(r["trend_state"], bucket) == r["regime_label"]
        if r["volatility_state"] in ("high", "low"):
            assert r["volatility_state"] == bucket


def test_missing_liquidity_and_derivatives_unavailable() -> None:
    f = _rules()
    assert (f["liquidity_state"] == "unavailable").all()
    assert (f["derivatives_status"] == "unavailable").all()
    assert f["funding_rate_zscore"].null_count() == f.height
    with_book = build_features(
        CANDLES, "1h", config=FAST_FEATURES, book_depth=synthetic_book_depth(T0, N)
    )
    g = _rules(with_book)
    assert set(g["liquidity_state"].unique()) == {"healthy", "thin", "stressed", "unavailable"}
    assert (g.filter(pl.col("depth_pctile").is_null())["liquidity_state"] == "unavailable").all()


def test_hysteresis_and_dwell_reduce_switching() -> None:
    no_damping = stability(_rules(cfg=RuleConfig(hysteresis=False, min_dwell=1)))
    hyst_only = stability(_rules(cfg=RuleConfig(min_dwell=1)))
    default = stability(_rules())
    assert default["switches"] <= hyst_only["switches"] < no_damping["switches"]
    assert default["mean_dwell_bars"] > no_damping["mean_dwell_bars"]
    assert default["share_runs_le_3_bars"] < no_damping["share_runs_le_3_bars"]


def test_confidence_is_uncalibrated_score_in_unit_interval() -> None:
    f = _rules().filter(pl.col("regime_label") != "unknown")
    assert not f["confidence_calibrated"].any()
    c = f["confidence"]
    assert c.null_count() == 0 and c.min() >= 0 and c.max() <= 1  # type: ignore[operator]


@settings(max_examples=10, deadline=None)
@given(cut=st.integers(min_value=100, max_value=N - 5))
def test_rules_no_look_ahead(cut: int) -> None:
    cut_time = T0 + timedelta(hours=cut)
    alt_feats = build_features(perturb_after(CANDLES, cut_time), "1h", config=FAST_FEATURES)
    before = pl.col("close_time") <= cut_time
    assert_frame_equal(_rules().filter(before), _rules(alt_feats).filter(before))


def test_reproducible() -> None:
    assert_frame_equal(_rules(), _rules())


def test_model_identity_tracks_config() -> None:
    default = rule_model_spec(RuleConfig(), FeatureConfig())
    assert (default.model_id, default.model_version, default.model_type) == (
        "regime_rules",
        "1.0.0",
        "rule_based",
    )
    custom = rule_model_spec(RuleConfig(min_dwell=5), FeatureConfig())
    assert (
        custom.model_id.startswith("regime_rules_custom_")
        and custom.params_hash != default.params_hash
    )


def test_invalid_config_rejected() -> None:
    with pytest.raises(ValueError):
        RuleConfig(min_dwell=0)
    with pytest.raises(ValueError):
        RuleConfig(trend_exit=2.0)

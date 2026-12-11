"""Walk-forward k-means / GMM / HMM: no look-ahead, reproducibility, mapping, filtering.

All data is SYNTHETIC (generated in-process)."""

from __future__ import annotations

from datetime import timedelta

import numpy as np
import polars as pl
import pytest
from hmmlearn.hmm import GaussianHMM
from polars.testing import assert_frame_equal

from quantlab.regime import classify
from quantlab.regime.features import FeatureConfig, build_features
from quantlab.regime.statmodels import (
    StatConfig,
    default_stat_config,
    forward_filter,
    map_states,
    stat_model_spec,
)
from tests.regime.synthetic import FAST_FEATURES, T0, perturb_after, synthetic_candles

N = 2300
CANDLES = synthetic_candles(N, seed=21)
FEATS = build_features(CANDLES, "1h", config=FAST_FEATURES)


def small(model: str, **kw: object) -> StatConfig:
    base: dict[str, object] = {
        "train_bars": 600,
        "min_train_rows": 400,
        "refit_every": 200,
        "max_iter": 50,
    }
    base.update(kw)
    return default_stat_config(model, **base)


def run(
    model: str, feats: pl.DataFrame = FEATS, **kw: object
) -> tuple[pl.DataFrame, list[dict[str, object]]]:
    r = classify(feats, model, stat_config=small(model, **kw), feature_config=FAST_FEATURES)
    return r.frame, r.diagnostics["refits"]


@pytest.mark.parametrize("model", ["kmeans", "gmm", "hmm"])
def test_no_look_ahead_perturbed_future(model: str) -> None:
    """Replacing all bars after a cut (inside a prediction block) leaves earlier labels,
    confidences and states bit-identical - including HMM forward filtering."""
    base, refits = run(model)
    first_refit = int(refits[0]["refit_index"])  # type: ignore[call-overload]
    for cut in (first_refit + 37, first_refit + 333):
        cut_time = T0 + timedelta(hours=cut)
        alt_feats = build_features(perturb_after(CANDLES, cut_time), "1h", config=FAST_FEATURES)
        alt, _ = run(model, alt_feats)
        before = pl.col("close_time") <= cut_time
        assert_frame_equal(base.filter(before), alt.filter(before))
        assert base.filter(before)["regime_label"].ne("unknown").sum() > 0
        # the future perturbation is visible after the cut (sanity: test is not vacuous)
        assert not base.filter(~before).equals(alt.filter(~before))


@pytest.mark.parametrize("model", ["kmeans", "gmm", "hmm"])
def test_truncation_equivalence(model: str) -> None:
    """Classifying only the data up to t gives the same labels as the full run up to t."""
    base, _ = run(model)
    cut_time = T0 + timedelta(hours=1900)
    trunc_feats = build_features(
        CANDLES.filter(pl.col("open_time") < cut_time), "1h", config=FAST_FEATURES
    )
    trunc, _ = run(model, trunc_feats)
    assert_frame_equal(trunc, base.filter(pl.col("close_time") <= cut_time))


@pytest.mark.parametrize("model", ["kmeans", "gmm", "hmm"])
def test_reproducible_with_seed(model: str) -> None:
    a, ra = run(model, seed=3)
    b, rb = run(model, seed=3)
    assert_frame_equal(a, b)
    assert ra == rb


def test_walk_forward_schedule_and_warmup() -> None:
    frame, refits = run("gmm")
    warm = FAST_FEATURES.warmup_bars("1h", "4h")
    assert [int(r["refit_index"]) for r in refits] == list(range(warm + 600, N, 200))  # type: ignore[call-overload]
    for r in refits:
        assert r["train_end_exclusive"] == r["refit_time"]  # training strictly before predicting
        assert int(r["n_train"]) <= 600  # type: ignore[call-overload]
    before_first = frame.filter(pl.col("open_time") < T0 + timedelta(hours=warm + 600))
    assert (before_first["regime_label"] == "unknown").all()
    after = frame.filter(pl.col("open_time") >= T0 + timedelta(hours=warm + 600))
    assert (after["regime_label"] != "unknown").all()


@pytest.mark.parametrize("model", ["kmeans", "gmm", "hmm"])
def test_insufficient_training_rows_leave_block_unknown(model: str) -> None:
    """A data gap: refits lacking training rows stay unknown; gap rows are unknown."""
    gap = CANDLES.filter(
        (pl.col("open_time") < T0 + timedelta(hours=1400))
        | (pl.col("open_time") >= T0 + timedelta(hours=1700))
    )
    frame, refits = run(model, build_features(gap, "1h", config=FAST_FEATURES), min_train_rows=600)
    skipped = [r for r in refits if "skipped" in r]
    assert skipped and len(skipped) < len(refits)
    for r in skipped:
        lo = T0 + timedelta(hours=int(r["refit_index"]))  # type: ignore[call-overload]
        block = frame.filter(
            (pl.col("open_time") >= lo) & (pl.col("open_time") < lo + timedelta(hours=200))
        )
        assert (block["regime_label"] == "unknown").all()
    # default min_train_rows: blocks containing the gap are predicted, gap rows stay unknown
    f2, _ = run(model, build_features(gap, "1h", config=FAST_FEATURES))
    near = f2.filter(
        (pl.col("open_time") >= T0 + timedelta(hours=1700))
        & (pl.col("open_time") < T0 + timedelta(hours=1720))
    )
    assert (near["regime_label"] == "unknown").all()  # windows touching the gap are null
    before = f2.filter(pl.col("open_time") < T0 + timedelta(hours=1400))
    assert (before["regime_label"] != "unknown").any()


def test_map_states_deterministic_from_means() -> None:
    cfg = default_stat_config("gmm")
    means = np.array(
        [
            [1.0, 0.8, 0.5, 0.6],  # bullish, high vol, positive momentum
            [-1.2, -0.7, -0.4, -0.5],  # bearish, low vol
            [0.1, -0.2, 0.0, 0.1],  # sideways, normal vol (bucket high)
        ]
    )
    m = map_states(means, cfg)
    assert m.labels == ["bullish_high_vol", "bearish_low_vol", "sideways_high_vol"]
    assert m.vol == [1, -1, 0] and m.momentum == [1, -1, 0]
    assert map_states(means, cfg) == m


def test_mapping_uses_training_window_only() -> None:
    """The mapping recorded at a refit is computed from that refit's fitted means; data after
    the refit point cannot change it (perturb everything after the refit)."""
    _, refits = run("gmm")
    r = refits[2]
    cut_time = T0 + timedelta(hours=int(r["refit_index"]))  # type: ignore[call-overload]
    alt_feats = build_features(perturb_after(CANDLES, cut_time), "1h", config=FAST_FEATURES)
    _, alt_refits = run("gmm", alt_feats)
    assert alt_refits[2]["state_labels"] == r["state_labels"]
    assert alt_refits[2]["state_means"] == r["state_means"]


def test_forward_filter_equals_prefix_posterior() -> None:
    """Filtered P(s_t | x_1..t) equals hmmlearn's posterior at the LAST row of the prefix
    x_1..t (where smoothing has no future to use) - and differs from the smoothed posterior."""
    rng = np.random.default_rng(0)
    x = np.r_[rng.normal(0, 1, (150, 2)), rng.normal(3, 0.5, (150, 2))]
    m = GaussianHMM(n_components=2, covariance_type="full", random_state=1, n_iter=30).fit(x)
    filt = forward_filter(x, m.startprob_, m.transmat_, m.means_, m.covars_)
    for t in (0, 10, 149, 150, 151, 299):
        assert filt[t] == pytest.approx(m.predict_proba(x[: t + 1])[-1], abs=1e-8)
    smoothed = m.predict_proba(x)
    assert not np.allclose(filt[:-1], smoothed[:-1])
    # NaN rows: prediction step only, still normalised
    x2 = x.copy()
    x2[5] = np.nan
    f2 = forward_filter(x2, m.startprob_, m.transmat_, m.means_, m.covars_)
    assert f2[5] == pytest.approx(f2[4] @ m.transmat_)
    assert f2.sum(axis=1) == pytest.approx(np.ones(300))


def test_confidence_semantics() -> None:
    for model in ("kmeans", "gmm", "hmm"):
        f, _ = run(model)
        known = f.filter(pl.col("regime_label") != "unknown")
        c = known["confidence"]
        assert c.min() >= 0 and c.max() <= 1 + 1e-9  # type: ignore[operator]
        assert not f["confidence_calibrated"].any()


def test_model_specs() -> None:
    fc = FeatureConfig()
    for m in ("kmeans", "gmm", "hmm"):
        spec = stat_model_spec(default_stat_config(m), fc)
        assert spec.model_id == f"regime_{m}" and spec.model_type == m
        assert spec.params["model"]["seed"] == 7
    custom = stat_model_spec(default_stat_config("hmm", seed=1), fc)
    assert custom.model_id.startswith("regime_hmm_custom_")
    with pytest.raises(ValueError):
        StatConfig(model_type="svm")

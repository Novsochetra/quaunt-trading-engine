"""Conditional / regression analysis on SYNTHETIC frames: planted effects, nulls, overlap."""

from __future__ import annotations

import numpy as np
import polars as pl
import pytest

from quantlab.research.analysis import (
    AnalysisConfig,
    AnalysisConfigError,
    analyze_conditional,
    analyze_regression,
)
from quantlab.research.frames import AnalysisFrame, MarketInputs, build_analysis_frame
from tests.research.synthetic import synthetic_candles


def _signal(n: int, seed: int, p: float = 0.3) -> np.ndarray:
    return np.random.default_rng(seed).random(n) < p


def _frame_with_signal(n: int, signal: np.ndarray, effect: float, seed: int) -> AnalysisFrame:
    """SYNTHETIC: bar t+1 return gets +effect when signal[t]; signal exposed as `extra`."""
    rng = np.random.default_rng(seed)
    r = rng.normal(0, 0.004, n)
    r[1:] += np.where(signal[:-1], effect, 0.0)
    c = synthetic_candles(n, returns=r, seed=seed)
    extra = pl.DataFrame({"open_time": c["open_time"], "sig": signal.astype(float)})
    # 'sig' is supplied as an external point-in-time column (like regime labels)
    af = build_analysis_frame(MarketInputs("1h", c, extra=extra), [], "log_return", [1, 4, 24])
    return AnalysisFrame(af.frame, af.timeframe, ("sig",), af.label, af.label_columns, af.features)


def _cfg(**kw: object) -> AnalysisConfig:
    base: dict[str, object] = {
        "method": "conditional_forward_returns",
        "test_name": "hac_t",
        "alpha": 0.05,
        "alternative": "two-sided",
        "correction": "holm",
        "overlap": "newey_west",
        "seed": 7,
        "n_boot": 300,
    }
    base.update(kw)
    return AnalysisConfig(**base)  # type: ignore[arg-type]


def test_planted_effect_is_detected() -> None:
    n = 6000
    af = _frame_with_signal(n, _signal(n, 1), effect=0.002, seed=2)
    out = analyze_conditional(af, "sig == 1", "complement", _cfg())
    h1 = next(t for t in out.tests if t["horizon_bars"] == 1)
    assert h1["significant_after_correction"] is True
    assert h1["effect_size"] > 0.3
    assert h1["ci_low"] > 0
    assert h1["n_treatment"] + h1["n_baseline"] == pytest.approx(n - 1, abs=2)


@pytest.mark.parametrize(
    "test_name,overlap",
    [
        ("hac_t", "newey_west"),
        ("welch_t", "non_overlapping"),
        ("mann_whitney", "non_overlapping"),
        ("block_bootstrap", "block_bootstrap"),
    ],
)
def test_no_effect_not_detected_at_alpha(test_name: str, overlap: str) -> None:
    n = 5000
    false_pos = 0
    for seed in range(8):
        af = _frame_with_signal(n, _signal(n, 100 + seed), effect=0.0, seed=200 + seed)
        out = analyze_conditional(
            af, "sig == 1", "complement", _cfg(test_name=test_name, overlap=overlap)
        )
        false_pos += sum(1 for t in out.tests if t["significant_after_correction"])
    # 8 seeds x 3 corrected horizons at alpha 0.05 (FWER-controlled per run)
    assert false_pos <= 2


def test_overlapping_labels_naive_test_overstates_significance() -> None:
    """Persistent (regime-like) signal + overlapping 24h labels: naive Welch on all rows
    rejects far more often than HAC / non-overlapping under the null."""
    naive = hac = nonover = 0
    n = 4000
    for seed in range(12):
        blocks = np.random.default_rng(seed).random(n // 48 + 1) < 0.5
        sig = np.repeat(blocks, 48)[:n]
        af = _frame_with_signal(n, sig, effect=0.0, seed=500 + seed)
        a = analyze_conditional(
            af,
            "sig == 1",
            "complement",
            _cfg(test_name="welch_t", overlap="none", correction="none"),
        )
        b = analyze_conditional(af, "sig == 1", "complement", _cfg(correction="none"))
        c = analyze_conditional(
            af,
            "sig == 1",
            "complement",
            _cfg(test_name="welch_t", overlap="non_overlapping", correction="none"),
        )
        h24 = next(x for x in a.tests if x["horizon_bars"] == 24)
        naive += int(h24["p_value"] < 0.05)
        hac += int(next(x for x in b.tests if x["horizon_bars"] == 24)["p_value"] < 0.05)
        nonover += int(next(x for x in c.tests if x["horizon_bars"] == 24)["p_value"] < 0.05)
        assert any("without overlap correction" in w for w in a.warnings)
    assert naive > hac and naive > nonover
    assert hac <= 3 and nonover <= 3


def test_non_overlapping_sampling_uses_every_hth_bar() -> None:
    n = 2400
    af = _frame_with_signal(n, _signal(n, 3), effect=0.0, seed=3)
    out = analyze_conditional(
        af, "sig == 1", "complement", _cfg(test_name="welch_t", overlap="non_overlapping")
    )
    t24 = next(t for t in out.tests if t["horizon_bars"] == 24)
    assert t24["n_treatment"] + t24["n_baseline"] == pytest.approx(n / 24, abs=2)


def test_where_baseline_zero_baseline_and_splits() -> None:
    n = 6000
    af = _frame_with_signal(n, _signal(n, 4), effect=0.002, seed=4)
    out = analyze_conditional(af, "sig == 1", "where: sig == 0", _cfg())
    assert out.tests[0]["n_baseline"] > 0
    zero = analyze_conditional(af, "sig == 1", "zero", _cfg())
    assert zero.tests[0]["n_baseline"] == 0
    assert zero.tests[0]["name"].endswith("mean_vs_zero")
    groups = {m.group for m in out.metrics if m.metric == "split.n_treatment"}
    assert groups == {"year=2023"}
    q = analyze_conditional(af, "sig == 1", "complement", _cfg(split_by=("quarter",)))
    assert {m.group for m in q.metrics if m.metric == "split.n_treatment"} >= {
        "quarter=2023Q1",
        "quarter=2023Q2",
    }
    cons = [m for m in q.metrics if m.metric == "stability.sign_consistency"]
    assert cons and all(m.value == 1.0 for m in cons if m.horizon_bars == 1)


def test_effect_driven_by_one_group_is_flagged() -> None:
    n = 8760
    sig = _signal(n, 9)
    rng = np.random.default_rng(9)
    r = rng.normal(0, 0.004, n)
    # effect only in the first quarter
    r[1:2160] += np.where(sig[:2159], 0.004, 0.0)
    c = synthetic_candles(n, returns=r)
    extra = pl.DataFrame({"open_time": c["open_time"], "sig": sig.astype(float)})
    af0 = build_analysis_frame(MarketInputs("1h", c, extra=extra), [], "log_return", [1])
    af = AnalysisFrame(af0.frame, "1h", ("sig",), af0.label, af0.label_columns, ())
    out = analyze_conditional(af, "sig == 1", "complement", _cfg(split_by=("quarter",)))
    assert out.tests[0]["significant_after_correction"]
    assert any("depends on quarter=2023Q1" in w for w in out.warnings)
    loo = next(m for m in out.metrics if m.metric == "stability.loo_max_p")
    assert loo.value is not None and loo.value > 0.05


def test_regime_column_split() -> None:
    n = 3000
    af = _frame_with_signal(n, _signal(n, 5), effect=0.002, seed=5)
    regime = np.where(np.arange(af.frame.height) % 500 < 250, "bull", "bear")
    frame = af.frame.with_columns(pl.Series("regime", regime))
    af2 = AnalysisFrame(frame, "1h", af.feature_columns, af.label, af.label_columns, ())
    out = analyze_conditional(
        af2, "sig == 1", "complement", _cfg(method="regime_conditional", split_by=("regime",))
    )
    assert {m.group for m in out.metrics if m.metric == "split.n_treatment"} == {
        "regime=bull",
        "regime=bear",
    }
    with pytest.raises(AnalysisConfigError):
        analyze_conditional(af2, "sig == 1", "complement", _cfg(method="regime_conditional"))


def test_invalid_configs_rejected() -> None:
    af = _frame_with_signal(500, _signal(500, 1), effect=0.0, seed=1)
    with pytest.raises(AnalysisConfigError):
        analyze_conditional(af, "sig == 1", "complement", _cfg(test_name="welch_t"))
    with pytest.raises(AnalysisConfigError):
        analyze_conditional(
            af,
            "sig == 1",
            "complement",
            _cfg(test_name="bootstrap", overlap="non_overlapping", seed=None),
        )
    with pytest.raises(AnalysisConfigError):
        analyze_conditional(af, "fwd_x > 1", "complement", _cfg())
    with pytest.raises(AnalysisConfigError):
        analyze_conditional(af, "sig == 1", "everything", _cfg())


def test_regression_and_correlation_detect_planted_slope() -> None:
    n = 5000
    rng = np.random.default_rng(11)
    x = rng.normal(size=n)
    r = rng.normal(0, 0.004, n)
    r[1:] += 0.001 * x[:-1]
    c = synthetic_candles(n, returns=r)
    extra = pl.DataFrame({"open_time": c["open_time"], "x": x})
    af0 = build_analysis_frame(MarketInputs("1h", c, extra=extra), [], "log_return", [1, 4])
    af = AnalysisFrame(af0.frame, "1h", ("x",), af0.label, af0.label_columns, ())
    reg = analyze_regression(af, "true", _cfg(method="regression"))
    t1 = next(t for t in reg.tests if t["horizon_bars"] == 1)
    assert t1["name"] == "ols_hac:x" and t1["significant_after_correction"]
    assert t1["ci_low"] < 0.001 < t1["ci_high"]
    cor = analyze_regression(af, "true", _cfg(method="correlation"), correlation=True)
    c1 = next(t for t in cor.tests if t["horizon_bars"] == 1)
    assert c1["effect_size"] > 0.15 and c1["significant_after_correction"]

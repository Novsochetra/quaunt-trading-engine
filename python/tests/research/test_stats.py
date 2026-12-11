"""Statistical functions against scipy/statsmodels references and known values."""

from __future__ import annotations

import math

import numpy as np
import pytest
import statsmodels.api as sm
from scipy import stats as sps
from statsmodels.stats.multitest import multipletests
from statsmodels.stats.power import TTestIndPower

from quantlab.research import stats


def _xy(seed: int = 1, shift: float = 0.3) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    return rng.normal(shift, 1.0, 80), rng.normal(0.0, 2.0, 120)


@pytest.mark.parametrize("alt", ["two-sided", "greater", "less"])
def test_welch_matches_scipy_and_ci_formula(alt: str) -> None:
    x, y = _xy()
    r = stats.welch_t_test(x, y, alt)  # type: ignore[arg-type]
    ref = sps.ttest_ind(x, y, equal_var=False, alternative=alt)
    assert r.statistic == pytest.approx(ref.statistic)
    assert r.p_value == pytest.approx(ref.pvalue)
    ci = ref.confidence_interval(0.95) if alt == "two-sided" else None
    if ci is not None:
        assert (r.ci_low, r.ci_high) == pytest.approx((ci.low, ci.high))
    assert r.diff == pytest.approx(x.mean() - y.mean())


def test_one_sample_and_mann_whitney_match_scipy() -> None:
    x, y = _xy()
    r = stats.one_sample_t_test(x)
    assert r.p_value == pytest.approx(sps.ttest_1samp(x, 0).pvalue)
    mw = stats.mann_whitney(x, y, "greater")
    ref = sps.mannwhitneyu(x, y, alternative="greater", method="asymptotic")
    assert mw.statistic == pytest.approx(ref.statistic)
    assert mw.p_value == pytest.approx(ref.pvalue)
    assert mw.details["rank_biserial"] == pytest.approx(2 * ref.statistic / (80 * 120) - 1)


def test_effect_sizes_known_values() -> None:
    x = np.array([2.0, 4.0, 6.0, 8.0])  # mean 5, var 20/3
    y = np.array([1.0, 2.0, 3.0, 4.0])  # mean 2.5, var 5/3
    sp = math.sqrt((3 * 20 / 3 + 3 * 5 / 3) / 6)
    assert stats.cohens_d(x, y) == pytest.approx(2.5 / sp)
    assert stats.hedges_g(x, y) == pytest.approx(2.5 / sp * (1 - 3 / (4 * 8 - 9)))
    assert stats.one_sample_d(np.array([1.0, 2.0, 3.0])) == pytest.approx(2.0)


def test_hac_matches_statsmodels() -> None:
    rng = np.random.default_rng(3)
    n = 600
    d = rng.random(n) < 0.3
    noise = np.convolve(rng.normal(size=n + 11), np.ones(12), "valid")[:n]
    y = 0.2 * d + noise
    xmat = sm.add_constant(d.astype(float))
    ref = sm.OLS(y, xmat).fit(cov_type="HAC", cov_kwds={"maxlags": 11, "use_correction": True})
    reg = stats.ols_hac(y, xmat, 11)
    np.testing.assert_allclose(reg.se, ref.bse)
    np.testing.assert_allclose(reg.pvalues, ref.pvalues)
    r = stats.hac_mean_diff(y, d, 11)
    assert r.diff == pytest.approx(y[d].mean() - y[~d].mean())
    assert r.p_value == pytest.approx(ref.pvalues[1])
    one = stats.hac_mean(y, 5)
    ref1 = sm.OLS(y, np.ones((n, 1))).fit(
        cov_type="HAC", cov_kwds={"maxlags": 5, "use_correction": True}
    )
    assert one.p_value == pytest.approx(ref1.pvalues[0])


def test_hac_correlation_slope_equals_pearson() -> None:
    rng = np.random.default_rng(4)
    x = rng.normal(size=500)
    y = 0.3 * x + rng.normal(size=500)
    r = stats.hac_correlation(x, y, 0)
    assert r.diff == pytest.approx(np.corrcoef(x, y)[0, 1])
    assert r.p_value is not None and r.p_value < 1e-6


@pytest.mark.parametrize(
    ("ours", "theirs"),
    [("bonferroni", "bonferroni"), ("holm", "holm"), ("benjamini_hochberg", "fdr_bh")],
)
def test_pvalue_adjustment_matches_statsmodels(ours: str, theirs: str) -> None:
    p = [0.01, 0.04, 0.03, 0.2, 0.001, 0.049, 0.5]
    ref = multipletests(p, method=theirs)[1]
    np.testing.assert_allclose(stats.adjust_pvalues(p, ours), ref)  # type: ignore[arg-type]


def test_pvalue_adjustment_skips_missing() -> None:
    adj = stats.adjust_pvalues([0.01, None, 0.02, float("nan")], "bonferroni")
    assert adj == [pytest.approx(0.02), None, pytest.approx(0.04), None]
    assert stats.adjust_pvalues([0.01, 0.02], "none") == [0.01, 0.02]


def test_min_detectable_effect_close_to_statsmodels() -> None:
    mde = stats.min_detectable_effect(200, 800, 0.05)
    ref = TTestIndPower().solve_power(nobs1=200, ratio=4, alpha=0.05, power=0.8)
    assert mde == pytest.approx(ref, rel=0.01)
    assert stats.sample_size_warnings(12, 1000, alpha=0.05)[0].startswith("small sample")
    assert any("underpowered" in w for w in stats.sample_size_warnings(40, 40, alpha=0.05))
    assert stats.sample_size_warnings(5000, 5000, alpha=0.05) == []


def test_bootstrap_seeded_reproducible_and_ci_contains_diff() -> None:
    x, y = _xy(5)
    a = stats.bootstrap_mean_diff(x, y, seed=11, n_boot=500)
    b = stats.bootstrap_mean_diff(x, y, seed=11, n_boot=500)
    c = stats.bootstrap_mean_diff(x, y, seed=12, n_boot=500)
    assert a == b
    assert a.ci_low != c.ci_low
    assert a.ci_low is not None and a.ci_high is not None
    assert a.ci_low < a.diff < a.ci_high  # type: ignore[operator]
    lo, hi = stats.bootstrap_ci(stats.median_diff, x, y, seed=1, n_boot=400)
    assert lo is not None and hi is not None and lo < stats.median_diff(x, y) < hi


def test_block_bootstrap_indices_and_wider_ci_under_autocorrelation() -> None:
    rng = np.random.default_rng(0)
    idx = stats.block_bootstrap_indices(10, 4, rng)
    assert idx.size == 10 and idx.min() >= 0 and idx.max() < 10
    # blocks are runs of consecutive (circular) indices
    assert all((idx[i + 1] - idx[i]) % 10 == 1 for i in (0, 1, 2))
    # strongly autocorrelated series: block bootstrap CI wider than iid CI
    n = 2000
    e = np.convolve(rng.normal(size=n + 23), np.ones(24), "valid")[:n]
    treat = (np.arange(n) // 100) % 2 == 0
    bb = stats.block_bootstrap_mean_diff(e, treat, block_length=48, seed=1, n_boot=400)
    iid = stats.bootstrap_mean_diff(e[treat], e[~treat], seed=1, n_boot=400)
    assert bb.ci_high - bb.ci_low > 2 * (iid.ci_high - iid.ci_low)  # type: ignore[operator]


def test_non_overlapping_mask() -> None:
    pos = np.arange(10, 30, dtype=np.int64)
    m = stats.non_overlapping_mask(pos, 4)
    assert pos[m].tolist() == [12, 16, 20, 24, 28]


def test_planted_effect_detected_and_null_not_detected_seeded() -> None:
    rng = np.random.default_rng(2024)
    detected = 0
    false_pos = 0
    trials = 200
    for _ in range(trials):
        x0, y0 = rng.normal(0, 1, 300), rng.normal(0, 1, 300)
        r0 = stats.welch_t_test(x0, y0)
        false_pos += int(r0.p_value is not None and r0.p_value <= 0.05)
        x1 = rng.normal(0.4, 1, 300)
        r1 = stats.welch_t_test(x1, y0)
        detected += int(r1.p_value is not None and r1.p_value <= 0.05)
    assert detected / trials > 0.95  # power for d=0.4, n=300 per group is ~0.99
    assert false_pos / trials < 0.09  # nominal 5% (binomial noise allowance)


def test_degenerate_inputs_return_none_not_nan() -> None:
    r = stats.welch_t_test(np.array([1.0]), np.array([1.0, 2.0]))
    assert r.p_value is None and r.statistic is None
    r = stats.welch_t_test(np.ones(5), np.ones(5))
    assert r.p_value is None
    assert stats.hedges_g(np.ones(3), np.ones(3)) is None

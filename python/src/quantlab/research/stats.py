"""Statistical analyzer: pure, deterministic functions reusable by every engine.

All functions take numpy arrays (NaNs must be removed by the caller unless stated), never read a
clock and use randomness only through an explicit ``seed``. Conventions:

* Two-sample functions compare ``x`` (treatment) with ``y`` (baseline); ``diff = mean(x) -
  mean(y)``. ``alternative='greater'`` tests ``mean(x) > mean(y)``.
* Confidence intervals are two-sided at ``ci_level`` regardless of the test alternative.
* Time-ordered inputs (``hac_*``, ``block_bootstrap_*``) must be sorted by time; HAC standard
  errors use the Newey-West (Bartlett) kernel with ``maxlags`` (``h - 1`` for ``h``-bar
  overlapping forward returns), normal reference distribution.
* p-value adjustments skip ``None``/NaN entries (they stay ``None``).

References for tests: scipy (``ttest_ind``, ``mannwhitneyu``), statsmodels (``OLS`` HAC,
``multipletests``, ``TTestIndPower``).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Literal

import numpy as np
import numpy.typing as npt
from scipy import stats as sps

Alternative = Literal["two-sided", "greater", "less"]
Correction = Literal["none", "bonferroni", "holm", "benjamini_hochberg"]
FloatArray = npt.NDArray[np.float64]

MIN_SAMPLE_WARN = 30
MIN_SAMPLE_BLOCK = 10


@dataclass(frozen=True)
class TestResult:
    """Outcome of one statistical test (two-sample or one-sample)."""

    name: str
    statistic: float | None
    p_value: float | None
    diff: float | None  # treatment - baseline (or mean - 0 for one-sample)
    ci_low: float | None
    ci_high: float | None
    ci_level: float
    n_treatment: int
    n_baseline: int
    treatment_mean: float | None
    baseline_mean: float | None
    df: float | None = None
    details: dict[str, float] = field(default_factory=dict)


def _f(x: float | np.floating | None) -> float | None:
    if x is None:
        return None
    v = float(x)
    return v if math.isfinite(v) else None


def as_array(values: Sequence[float] | npt.ArrayLike) -> FloatArray:
    return np.asarray(values, dtype=np.float64)


def finite(values: npt.ArrayLike) -> FloatArray:
    a = as_array(values)
    return a[np.isfinite(a)]


def p_from_z(z: float, alternative: Alternative) -> float:
    if alternative == "two-sided":
        return float(2 * sps.norm.sf(abs(z)))
    if alternative == "greater":
        return float(sps.norm.sf(z))
    return float(sps.norm.cdf(z))


# ------------------------------------------------------------------------------- effect sizes
def pooled_sd(x: FloatArray, y: FloatArray) -> float | None:
    nx, ny = x.size, y.size
    if nx < 2 or ny < 2:
        return None
    v = ((nx - 1) * x.var(ddof=1) + (ny - 1) * y.var(ddof=1)) / (nx + ny - 2)
    return float(math.sqrt(v)) if v > 0 else None


def cohens_d(x: FloatArray, y: FloatArray) -> float | None:
    """Standardised mean difference using the pooled standard deviation (ddof=1)."""
    s = pooled_sd(x, y)
    if s is None:
        return None
    return float((x.mean() - y.mean()) / s)


def hedges_g(x: FloatArray, y: FloatArray) -> float | None:
    """Cohen's d with the small-sample correction ``J = 1 - 3 / (4 (nx + ny) - 9)``."""
    d = cohens_d(x, y)
    if d is None:
        return None
    n = x.size + y.size
    return float(d * (1 - 3 / (4 * n - 9)))


def one_sample_d(x: FloatArray) -> float | None:
    if x.size < 2:
        return None
    s = float(x.std(ddof=1))
    return float(x.mean() / s) if s > 0 else None


# ----------------------------------------------------------------------------- classic tests
def welch_t_test(
    x: FloatArray, y: FloatArray, alternative: Alternative = "two-sided", ci_level: float = 0.95
) -> TestResult:
    """Welch's unequal-variance t-test with a Welch-Satterthwaite CI for the mean difference."""
    nx, ny = x.size, y.size
    if nx < 2 or ny < 2:
        return _empty("welch_t", x, y, ci_level)
    vx, vy = x.var(ddof=1) / nx, y.var(ddof=1) / ny
    se = math.sqrt(vx + vy)
    diff = float(x.mean() - y.mean())
    if se == 0:
        return _empty("welch_t", x, y, ci_level)
    res = sps.ttest_ind(x, y, equal_var=False, alternative=alternative)
    df = (vx + vy) ** 2 / (vx**2 / (nx - 1) + vy**2 / (ny - 1))
    q = float(sps.t.ppf(0.5 + ci_level / 2, df))
    return TestResult(
        "welch_t",
        _f(res.statistic),
        _f(res.pvalue),
        diff,
        diff - q * se,
        diff + q * se,
        ci_level,
        nx,
        ny,
        float(x.mean()),
        float(y.mean()),
        df=float(df),
        details={"se": se},
    )


def one_sample_t_test(
    x: FloatArray, alternative: Alternative = "two-sided", ci_level: float = 0.95
) -> TestResult:
    n = x.size
    if n < 2 or float(x.std(ddof=1)) == 0:
        return _empty("one_sample_t", x, np.empty(0), ci_level)
    res = sps.ttest_1samp(x, 0.0, alternative=alternative)
    se = float(x.std(ddof=1) / math.sqrt(n))
    q = float(sps.t.ppf(0.5 + ci_level / 2, n - 1))
    m = float(x.mean())
    return TestResult(
        "one_sample_t",
        _f(res.statistic),
        _f(res.pvalue),
        m,
        m - q * se,
        m + q * se,
        ci_level,
        n,
        0,
        m,
        0.0,
        df=float(n - 1),
        details={"se": se},
    )


def mann_whitney(
    x: FloatArray, y: FloatArray, alternative: Alternative = "two-sided", ci_level: float = 0.95
) -> TestResult:
    """Mann-Whitney U (asymptotic, tie-corrected). ``diff`` is the median difference; the CI is
    not computed here (use :func:`bootstrap_ci` for a median-difference CI).

    ``details['rank_biserial']`` = ``2 U / (nx ny) - 1`` (P(x > y) - P(x < y))."""
    nx, ny = x.size, y.size
    if nx < 1 or ny < 1:
        return _empty("mann_whitney", x, y, ci_level)
    res = sps.mannwhitneyu(x, y, alternative=alternative, method="asymptotic")
    u = float(res.statistic)
    return TestResult(
        "mann_whitney",
        u,
        _f(res.pvalue),
        float(np.median(x) - np.median(y)),
        None,
        None,
        ci_level,
        nx,
        ny,
        float(x.mean()),
        float(y.mean()),
        details={"rank_biserial": 2 * u / (nx * ny) - 1},
    )


def _empty(name: str, x: FloatArray, y: FloatArray, ci_level: float) -> TestResult:
    return TestResult(
        name,
        None,
        None,
        float(x.mean() - y.mean()) if x.size and y.size else None,
        None,
        None,
        ci_level,
        int(x.size),
        int(y.size),
        float(x.mean()) if x.size else None,
        float(y.mean()) if y.size else None,
    )


# -------------------------------------------------------------------------------- HAC / OLS
@dataclass(frozen=True)
class RegressionResult:
    params: FloatArray
    se: FloatArray
    tvalues: FloatArray
    pvalues: FloatArray  # two-sided, normal reference
    nobs: int
    maxlags: int
    r2: float


def newey_west_cov(xmat: FloatArray, resid: FloatArray, maxlags: int) -> FloatArray:
    """Newey-West HAC covariance of OLS coefficients (Bartlett kernel, small-sample factor
    ``n / (n - k)``) - identical to statsmodels ``cov_type='HAC', use_correction=True``."""
    n, k = xmat.shape
    xu = xmat * resid[:, None]
    s = xu.T @ xu
    for lag in range(1, maxlags + 1):
        w = 1 - lag / (maxlags + 1)
        g = xu[lag:].T @ xu[:-lag]
        s += w * (g + g.T)
    bread = np.linalg.inv(xmat.T @ xmat)
    cov: FloatArray = bread @ s @ bread * (n / (n - k))
    return cov


def ols_hac(y: FloatArray, xmat: FloatArray, maxlags: int) -> RegressionResult:
    """OLS of ``y`` on ``xmat`` (caller adds a constant column) with Newey-West standard errors.

    ``maxlags=0`` gives White heteroskedasticity-robust (HC0 with df correction) errors."""
    n, k = xmat.shape
    if n <= k:
        raise ValueError(f"need more observations ({n}) than regressors ({k})")
    params, *_ = np.linalg.lstsq(xmat, y, rcond=None)
    resid = y - xmat @ params
    cov = newey_west_cov(xmat, resid, max(0, maxlags))
    se = np.sqrt(np.clip(np.diag(cov), 0, None))
    with np.errstate(divide="ignore", invalid="ignore"):
        tv = np.where(se > 0, params / se, np.nan)
    pv = 2 * sps.norm.sf(np.abs(tv))
    tss = float(((y - y.mean()) ** 2).sum())
    r2 = 1 - float((resid**2).sum()) / tss if tss > 0 else 0.0
    return RegressionResult(params, se, tv, pv, n, maxlags, r2)


def hac_mean_diff(
    values: FloatArray,
    treatment: npt.NDArray[np.bool_],
    maxlags: int,
    alternative: Alternative = "two-sided",
    ci_level: float = 0.95,
) -> TestResult:
    """Difference in means via ``y = a + b 1[treatment] + e`` with Newey-West SEs.

    ``values`` / ``treatment`` must be the time-ordered union of treatment and baseline rows."""
    x, y = values[treatment], values[~treatment]
    if x.size < 2 or y.size < 2:
        return _empty("hac_t", x, y, ci_level)
    xmat = np.column_stack([np.ones(values.size), treatment.astype(np.float64)])
    reg = ols_hac(values, xmat, maxlags)
    b, se = float(reg.params[1]), float(reg.se[1])
    if not se > 0:
        return _empty("hac_t", x, y, ci_level)
    z = b / se
    q = float(sps.norm.ppf(0.5 + ci_level / 2))
    return TestResult(
        "hac_t",
        z,
        p_from_z(z, alternative),
        b,
        b - q * se,
        b + q * se,
        ci_level,
        int(x.size),
        int(y.size),
        float(x.mean()),
        float(y.mean()),
        details={"se": se, "maxlags": float(maxlags)},
    )


def hac_mean(
    values: FloatArray, maxlags: int, alternative: Alternative = "two-sided", ci_level: float = 0.95
) -> TestResult:
    """One-sample HAC test of ``mean(values) = 0`` (time-ordered values)."""
    if values.size < 3:
        return _empty("hac_t_one_sample", values, np.empty(0), ci_level)
    reg = ols_hac(values, np.ones((values.size, 1)), maxlags)
    b, se = float(reg.params[0]), float(reg.se[0])
    if not se > 0:
        return _empty("hac_t_one_sample", values, np.empty(0), ci_level)
    z = b / se
    q = float(sps.norm.ppf(0.5 + ci_level / 2))
    return TestResult(
        "hac_t_one_sample",
        z,
        p_from_z(z, alternative),
        b,
        b - q * se,
        b + q * se,
        ci_level,
        int(values.size),
        0,
        b,
        0.0,
        details={"se": se, "maxlags": float(maxlags)},
    )


def hac_correlation(
    x: FloatArray,
    y: FloatArray,
    maxlags: int,
    alternative: Alternative = "two-sided",
    ci_level: float = 0.95,
) -> TestResult:
    """Pearson correlation with a HAC t-statistic (slope of standardised ``y`` on standardised
    ``x``). ``diff`` holds the correlation coefficient; CI is the HAC Wald interval clipped to
    [-1, 1]."""
    n = x.size
    if n < 4 or x.std() == 0 or y.std() == 0:
        return _empty("pearson_hac", x, y, ci_level)
    zx = (x - x.mean()) / x.std()
    zy = (y - y.mean()) / y.std()
    reg = ols_hac(zy, np.column_stack([np.ones(n), zx]), maxlags)
    r, se = float(reg.params[1]), float(reg.se[1])
    z = r / se if se > 0 else math.nan
    q = float(sps.norm.ppf(0.5 + ci_level / 2))
    return TestResult(
        "pearson_hac",
        _f(z),
        _f(p_from_z(z, alternative)) if math.isfinite(z) else None,
        r,
        max(-1.0, r - q * se),
        min(1.0, r + q * se),
        ci_level,
        n,
        0,
        float(y.mean()),
        None,
        details={"se": se, "maxlags": float(maxlags)},
    )


# --------------------------------------------------------------------------------- bootstrap
def block_bootstrap_indices(
    n: int, block_length: int, rng: np.random.Generator
) -> npt.NDArray[np.int64]:
    """One circular moving-block bootstrap resample of ``range(n)`` (length ``n``)."""
    block_length = max(1, min(block_length, n))
    n_blocks = math.ceil(n / block_length)
    starts = rng.integers(0, n, size=n_blocks)
    idx = (starts[:, None] + np.arange(block_length)[None, :]) % n
    out: npt.NDArray[np.int64] = idx.reshape(-1)[:n].astype(np.int64)
    return out


def default_block_length(n: int, horizon: int) -> int:
    """At least the label horizon (overlap length) and ``n^(1/3)``."""
    return int(max(horizon, math.ceil(float(n) ** (1 / 3)), 1))


def _boot_p(
    boot: FloatArray, observed: float, alternative: Alternative, null_value: float = 0.0
) -> float:
    """p-value from the bootstrap distribution re-centred on the null (``boot - observed``)."""
    centred = boot - observed
    obs = observed - null_value
    b = boot.size
    if alternative == "two-sided":
        k = int(np.sum(np.abs(centred) >= abs(obs)))
    elif alternative == "greater":
        k = int(np.sum(centred >= obs))
    else:
        k = int(np.sum(centred <= obs))
    return (k + 1) / (b + 1)


def bootstrap_mean_diff(
    x: FloatArray,
    y: FloatArray,
    *,
    seed: int,
    n_boot: int = 2000,
    alternative: Alternative = "two-sided",
    ci_level: float = 0.95,
) -> TestResult:
    """IID bootstrap of ``mean(x) - mean(y)`` (independent resampling of each group):
    percentile CI and a re-centred bootstrap p-value."""
    if x.size < 2 or y.size < 2:
        return _empty("bootstrap", x, y, ci_level)
    rng = np.random.default_rng(seed)
    bx = x[rng.integers(0, x.size, size=(n_boot, x.size))].mean(axis=1)
    by = y[rng.integers(0, y.size, size=(n_boot, y.size))].mean(axis=1)
    boot = bx - by
    diff = float(x.mean() - y.mean())
    lo, hi = np.quantile(boot, [0.5 - ci_level / 2, 0.5 + ci_level / 2])
    return TestResult(
        "bootstrap",
        diff / float(boot.std(ddof=1)) if boot.std(ddof=1) > 0 else None,
        _boot_p(boot, diff, alternative),
        diff,
        float(lo),
        float(hi),
        ci_level,
        int(x.size),
        int(y.size),
        float(x.mean()),
        float(y.mean()),
        details={"n_boot": float(n_boot), "seed": float(seed)},
    )


def block_bootstrap_mean_diff(
    values: FloatArray,
    treatment: npt.NDArray[np.bool_],
    *,
    block_length: int,
    seed: int,
    n_boot: int = 2000,
    alternative: Alternative = "two-sided",
    ci_level: float = 0.95,
) -> TestResult:
    """Circular moving-block bootstrap of the time-ordered ``(value, treatment)`` pairs; keeps
    the serial dependence (e.g. overlapping forward returns) inside blocks."""
    x, y = values[treatment], values[~treatment]
    if x.size < 2 or y.size < 2:
        return _empty("block_bootstrap", x, y, ci_level)
    rng = np.random.default_rng(seed)
    t = treatment.astype(np.float64)
    vt = values * t
    vb = values * (1 - t)
    boot = np.empty(n_boot)
    for i in range(n_boot):
        idx = block_bootstrap_indices(values.size, block_length, rng)
        nt = t[idx].sum()
        nb = idx.size - nt
        boot[i] = vt[idx].sum() / nt - vb[idx].sum() / nb if nt > 0 and nb > 0 else np.nan
    boot = boot[np.isfinite(boot)]
    diff = float(x.mean() - y.mean())
    lo, hi = np.quantile(boot, [0.5 - ci_level / 2, 0.5 + ci_level / 2])
    sd = float(boot.std(ddof=1))
    return TestResult(
        "block_bootstrap",
        diff / sd if sd > 0 else None,
        _boot_p(boot, diff, alternative),
        diff,
        float(lo),
        float(hi),
        ci_level,
        int(x.size),
        int(y.size),
        float(x.mean()),
        float(y.mean()),
        details={
            "n_boot": float(boot.size),
            "seed": float(seed),
            "block_length": float(block_length),
        },
    )


def bootstrap_ci(
    stat: Callable[[FloatArray, FloatArray], float],
    x: FloatArray,
    y: FloatArray,
    *,
    seed: int,
    n_boot: int = 2000,
    ci_level: float = 0.95,
    block_length: int | None = None,
) -> tuple[float | None, float | None]:
    """Percentile CI of a two-sample statistic (e.g. median difference). With
    ``block_length`` each group is resampled with circular blocks (time order preserved)."""
    if x.size < 2 or y.size < 2:
        return None, None
    rng = np.random.default_rng(seed)
    out = np.empty(n_boot)
    for i in range(n_boot):
        if block_length:
            xi = x[block_bootstrap_indices(x.size, block_length, rng)]
            yi = y[block_bootstrap_indices(y.size, block_length, rng)]
        else:
            xi = x[rng.integers(0, x.size, size=x.size)]
            yi = y[rng.integers(0, y.size, size=y.size)]
        out[i] = stat(xi, yi)
    lo, hi = np.quantile(out, [0.5 - ci_level / 2, 0.5 + ci_level / 2])
    return float(lo), float(hi)


def median_diff(x: FloatArray, y: FloatArray) -> float:
    return float(np.median(x) - np.median(y))


# -------------------------------------------------------------------------- multiple testing
def adjust_pvalues(pvalues: Sequence[float | None], method: Correction) -> list[float | None]:
    """Family-wise (Bonferroni, Holm) or FDR (Benjamini-Hochberg) adjusted p-values.

    ``None``/NaN entries are excluded from the family and returned as ``None``."""
    idx = [i for i, p in enumerate(pvalues) if p is not None and math.isfinite(p)]
    out: list[float | None] = [None] * len(pvalues)
    m = len(idx)
    if m == 0:
        return out
    p = np.array([float(pvalues[i]) for i in idx])  # type: ignore[arg-type]
    if method == "none":
        adj = p.copy()
    elif method == "bonferroni":
        adj = np.minimum(p * m, 1.0)
    elif method == "holm":
        order = np.argsort(p, kind="mergesort")
        stepped = np.maximum.accumulate((m - np.arange(m)) * p[order])
        adj = np.empty(m)
        adj[order] = np.minimum(stepped, 1.0)
    elif method == "benjamini_hochberg":
        order = np.argsort(p, kind="mergesort")
        ranked = p[order] * m / np.arange(1, m + 1)
        stepped = np.minimum.accumulate(ranked[::-1])[::-1]
        adj = np.empty(m)
        adj[order] = np.minimum(stepped, 1.0)
    else:
        raise ValueError(f"unknown correction {method!r}")
    for j, i in enumerate(idx):
        out[i] = float(adj[j])
    return out


# ------------------------------------------------------------------- overlap & sample sizing
def non_overlapping_mask(
    positions: npt.NDArray[np.int64], horizon: int, offset: int = 0
) -> npt.NDArray[np.bool_]:
    """Rows whose regular-grid bar position is ``offset (mod horizon)``: their ``horizon``-bar
    forward windows never overlap."""
    mask: npt.NDArray[np.bool_] = (positions % horizon) == (offset % horizon)
    return mask


def min_detectable_effect(
    n_treatment: float, n_baseline: float, alpha: float, power: float = 0.8
) -> float | None:
    """Smallest Cohen's d detectable (two-sided) with the given power (normal approximation)."""
    if n_treatment < 2 or n_baseline < 2:
        return None
    z = float(sps.norm.ppf(1 - alpha / 2) + sps.norm.ppf(power))
    return z * math.sqrt(1 / n_treatment + 1 / n_baseline)


def sample_size_warnings(
    n_treatment: int,
    n_baseline: int,
    *,
    alpha: float,
    effective_divisor: float = 1.0,
    label: str = "",
) -> list[str]:
    """Human-readable warnings about small or underpowered samples.

    ``effective_divisor`` (e.g. the horizon for overlapping labels) scales the effective
    number of independent observations used for the power estimate."""
    out: list[str] = []
    prefix = f"{label}: " if label else ""
    if n_treatment < MIN_SAMPLE_WARN or (0 < n_baseline < MIN_SAMPLE_WARN):
        out.append(
            f"{prefix}small sample (n_treatment={n_treatment}, n_baseline={n_baseline}; "
            f"minimum recommended {MIN_SAMPLE_WARN})"
        )
    if n_baseline > 0:
        eff_t, eff_b = n_treatment / effective_divisor, n_baseline / effective_divisor
        mde = min_detectable_effect(eff_t, eff_b, alpha)
        if mde is None or mde > 0.5:
            out.append(
                f"{prefix}underpowered: minimum detectable effect at 80% power is "
                f"d={'n/a' if mde is None else f'{mde:.2f}'} "
                f"(effective n {eff_t:.0f} vs {eff_b:.0f})"
            )
    return out

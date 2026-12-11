"""Pure statistics used by the validators: daily returns, Sharpe inference, drawdown and tail risk.

Conventions (tested in ``tests/validation/test_measures.py``):

* **Daily returns** - the equity at the last bar close of each UTC calendar day (bars are
  assigned to the day of their ``open_time``); ``r_d = E_d / E_{d-1} - 1`` with ``E_{-1}`` = the
  initial capital. Crypto trades 24/7: 365 periods per year.
* **Annualised Sharpe** of daily returns ``mean / std(ddof=1) * sqrt(365)`` (risk-free = 0).
* **Probabilistic Sharpe Ratio** (Bailey & Lopez de Prado 2012), per-period Sharpe ``SR``,
  ``n`` observations, skewness ``g3``, (non-excess) kurtosis ``g4``::

      PSR(SR*) = Phi( (SR - SR*) * sqrt(n - 1) / sqrt(1 - g3 * SR + (g4 - 1) / 4 * SR^2) )

* **Deflated Sharpe Ratio** (Bailey & Lopez de Prado 2014): ``DSR = PSR(SR0)`` where ``SR0`` is
  the expected maximum Sharpe of ``N`` independent zero-skill trials::

      SR0 = sqrt(V) * ((1 - gamma) * Phi^-1(1 - 1/N) + gamma * Phi^-1(1 - 1/(N e)))

  ``gamma`` = Euler-Mascheroni constant, ``V`` = variance of the trials' per-period Sharpe
  ratios. When the trial Sharpes are unknown ``V`` = the estimator variance of a Sharpe ratio
  under the null, ``1 / (n - 1)`` (documented approximation). ``N <= 1`` gives ``SR0 = 0``
  (DSR = PSR against zero).
* **Bootstrap** - circular moving-block bootstrap of daily returns
  (:func:`quantlab.research.stats.block_bootstrap_indices`) with an explicit seed; block length
  at least the label horizon (maximum holding period in days) so overlapping trades stay in one
  block (purged resampling).
* **Expected shortfall** ``CVaR_a`` = mean of the returns at or below the empirical
  ``(1 - a)`` quantile (a negative fraction; reported as a return, not a loss).
* **Drawdown duration** - the longest run of consecutive bars (or days) below the running peak.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np
import numpy.typing as npt
import polars as pl
from scipy import stats as sps

from quantlab.research.stats import block_bootstrap_indices, default_block_length

FloatArray = npt.NDArray[np.float64]
EULER_GAMMA = 0.5772156649015329
DAYS_PER_YEAR = 365.0


def _f(x: float | np.floating[Any] | None) -> float | None:
    if x is None:
        return None
    v = float(x)
    return v if math.isfinite(v) else None


# ---------------------------------------------------------------------------- returns
def daily_equity(equity: pl.DataFrame) -> pl.DataFrame:
    """Last equity of each UTC day (by bar ``open_time``): columns ``day``, ``equity``."""
    if equity.height == 0:
        return pl.DataFrame(
            {"day": [], "equity": []}, schema={"day": pl.Date, "equity": pl.Float64}
        )
    return (
        equity.select(pl.col("open_time").dt.date().alias("day"), pl.col("equity"))
        .group_by("day", maintain_order=True)
        .agg(pl.col("equity").last())
        .sort("day")
    )


def daily_returns(equity: pl.DataFrame, initial_capital: float) -> FloatArray:
    eq = daily_equity(equity)["equity"].to_numpy().astype(float)
    if eq.size == 0:
        return np.empty(0)
    prev = np.concatenate([[initial_capital], eq[:-1]])
    with np.errstate(divide="ignore", invalid="ignore"):
        r = np.where(prev > 0, eq / prev - 1.0, np.nan)
    out: FloatArray = r[np.isfinite(r)]
    return out


def sharpe_per_period(r: FloatArray) -> float | None:
    r = r[np.isfinite(r)]
    if r.size < 2:
        return None
    sd = float(np.std(r, ddof=1))
    if not sd > 0:
        return None
    return _f(float(np.mean(r)) / sd)


def annualised_sharpe(r: FloatArray, periods_per_year: float = DAYS_PER_YEAR) -> float | None:
    s = sharpe_per_period(r)
    return None if s is None else s * math.sqrt(periods_per_year)


# ---------------------------------------------------------------------------- Sharpe inference
def probabilistic_sharpe(
    sr: float, n: int, skew: float, kurt: float, sr_star: float
) -> float | None:
    """PSR: probability that the true per-period Sharpe exceeds ``sr_star`` (see module doc)."""
    if n < 2:
        return None
    denom = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if not denom > 0:
        return None
    return _f(float(sps.norm.cdf((sr - sr_star) * math.sqrt(n - 1) / math.sqrt(denom))))


def expected_max_sharpe(n_trials: int, var_sr: float) -> float:
    """Expected maximum per-period Sharpe of ``n_trials`` zero-skill trials (``SR0``)."""
    if n_trials <= 1 or not var_sr > 0:
        return 0.0
    n = float(n_trials)
    a = float(sps.norm.ppf(1.0 - 1.0 / n))
    b = float(sps.norm.ppf(1.0 - 1.0 / (n * math.e)))
    return math.sqrt(var_sr) * ((1.0 - EULER_GAMMA) * a + EULER_GAMMA * b)


@dataclass(frozen=True)
class DeflatedSharpe:
    sharpe: float | None  # per-period (daily)
    sharpe_annualised: float | None
    sr0: float  # per-period benchmark (expected max of N null trials)
    sr0_annualised: float
    psr_zero: float | None  # PSR against 0
    dsr: float | None  # PSR against SR0
    n_obs: int
    skew: float | None
    kurtosis: float | None
    n_trials: int
    var_source: str  # 'trials' | 'null_approximation'


def deflated_sharpe(
    r: FloatArray,
    n_trials: int,
    trial_sharpes_per_period: FloatArray | None = None,
    periods_per_year: float = DAYS_PER_YEAR,
) -> DeflatedSharpe:
    r = r[np.isfinite(r)]
    n = int(r.size)
    sr = sharpe_per_period(r)
    skew = kurt = None
    if n >= 3 and sr is not None:
        skew = _f(float(sps.skew(r, bias=False)))
        kurt = _f(float(sps.kurtosis(r, fisher=False, bias=False)))
    ts = (
        None
        if trial_sharpes_per_period is None
        else trial_sharpes_per_period[np.isfinite(trial_sharpes_per_period)]
    )
    if ts is not None and ts.size >= 2 and float(np.var(ts, ddof=1)) > 0:
        var_sr, source = float(np.var(ts, ddof=1)), "trials"
    else:
        var_sr, source = (1.0 / (n - 1) if n > 1 else 0.0), "null_approximation"
    sr0 = expected_max_sharpe(max(1, n_trials), var_sr)
    psr0 = dsr = None
    if sr is not None and skew is not None and kurt is not None:
        psr0 = probabilistic_sharpe(sr, n, skew, kurt, 0.0)
        dsr = probabilistic_sharpe(sr, n, skew, kurt, sr0)
    ann = math.sqrt(periods_per_year)
    return DeflatedSharpe(
        sharpe=sr,
        sharpe_annualised=None if sr is None else sr * ann,
        sr0=sr0,
        sr0_annualised=sr0 * ann,
        psr_zero=psr0,
        dsr=dsr,
        n_obs=n,
        skew=skew,
        kurtosis=kurt,
        n_trials=max(1, n_trials),
        var_source=source,
    )


def sharpe_ci(
    r: FloatArray,
    *,
    seed: int,
    n_boot: int = 2000,
    ci_level: float = 0.90,
    horizon: int = 1,
    periods_per_year: float = DAYS_PER_YEAR,
) -> tuple[float | None, float | None]:
    """Percentile block-bootstrap CI of the annualised Sharpe of ``r``."""
    r = r[np.isfinite(r)]
    if r.size < 10:
        return None, None
    rng = np.random.default_rng(seed)
    bl = default_block_length(int(r.size), horizon)
    vals = np.empty(n_boot)
    for i in range(n_boot):
        s = annualised_sharpe(r[block_bootstrap_indices(int(r.size), bl, rng)], periods_per_year)
        vals[i] = np.nan if s is None else s
    vals = vals[np.isfinite(vals)]
    if vals.size == 0:
        return None, None
    lo, hi = np.quantile(vals, [0.5 - ci_level / 2, 0.5 + ci_level / 2])
    return _f(lo), _f(hi)


# ---------------------------------------------------------------------------- drawdown / tail
def drawdown_path(values: FloatArray, initial: float) -> FloatArray:
    e = np.concatenate([[initial], values.astype(float)])
    peak = np.maximum.accumulate(e)
    with np.errstate(divide="ignore", invalid="ignore"):
        dd: FloatArray = np.where(peak > 0, 1.0 - e / peak, np.nan)[1:]
    return dd


def max_drawdown(values: FloatArray, initial: float) -> float | None:
    if values.size == 0:
        return None
    dd = drawdown_path(values, initial)
    return _f(float(np.nanmax(dd))) if np.isfinite(dd).any() else None


def longest_underwater(values: FloatArray, initial: float) -> int:
    """Longest run of consecutive observations strictly below the running peak."""
    if values.size == 0:
        return 0
    under = drawdown_path(values, initial) > 1e-12
    best = cur = 0
    for u in under:
        cur = cur + 1 if u else 0
        best = max(best, cur)
    return best


def expected_shortfall(r: FloatArray, alpha: float = 0.95) -> float | None:
    r = r[np.isfinite(r)]
    if r.size < 5:
        return None
    q = float(np.quantile(r, 1.0 - alpha))
    return _f(float(np.mean(r[r <= q])))


def worst_window_return(r: FloatArray, window: int) -> float | None:
    """Worst compounded return over any ``window`` consecutive periods (or the whole series)."""
    r = r[np.isfinite(r)]
    if r.size == 0:
        return None
    w = min(window, int(r.size))
    logs = np.log1p(np.clip(r, -0.999999, None))
    c = np.concatenate([[0.0], np.cumsum(logs)])
    sums = c[w:] - c[:-w]
    return _f(float(np.expm1(sums.min())))


def bootstrap_max_drawdown(
    r: FloatArray, *, seed: int, n_boot: int = 1000, horizon: int = 1
) -> dict[str, float | None]:
    """Distribution of the maximum drawdown of block-bootstrapped daily return paths."""
    r = r[np.isfinite(r)]
    if r.size < 10:
        return {"p50": None, "p95": None, "p99": None, "mean": None}
    rng = np.random.default_rng(seed)
    bl = default_block_length(int(r.size), horizon)
    out = np.empty(n_boot)
    for i in range(n_boot):
        path = np.cumprod(1.0 + r[block_bootstrap_indices(int(r.size), bl, rng)])
        out[i] = max_drawdown(path, 1.0) or 0.0
    p50, p95, p99 = np.quantile(out, [0.5, 0.95, 0.99])
    return {"p50": _f(p50), "p95": _f(p95), "p99": _f(p99), "mean": _f(float(out.mean()))}


def tail_risk(
    equity: pl.DataFrame, initial_capital: float, *, seed: int, horizon_days: int = 1
) -> dict[str, float | None]:
    """Drawdown and tail measures of one backtest equity curve (see module doc)."""
    eq = equity["equity"].to_numpy().astype(float) if equity.height else np.empty(0)
    prev = np.concatenate([[initial_capital], eq[:-1]]) if eq.size else np.empty(0)
    with np.errstate(divide="ignore", invalid="ignore"):
        bar_r = np.where(prev > 0, eq / prev - 1.0, np.nan) if eq.size else np.empty(0)
    dr = daily_returns(equity, initial_capital)
    deq = daily_equity(equity)["equity"].to_numpy().astype(float)
    boot = bootstrap_max_drawdown(dr, seed=seed, horizon=horizon_days)
    return {
        "max_drawdown": max_drawdown(eq, initial_capital),
        "max_drawdown_duration_bars": float(longest_underwater(eq, initial_capital)),
        "max_drawdown_duration_days": float(longest_underwater(deq, initial_capital)),
        "worst_bar_return": _f(float(np.nanmin(bar_r))) if np.isfinite(bar_r).any() else None,
        "worst_day_return": _f(float(dr.min())) if dr.size else None,
        "worst_week_return": worst_window_return(dr, 7),
        "cvar95_bar": expected_shortfall(bar_r, 0.95),
        "cvar95_daily": expected_shortfall(dr, 0.95),
        "cvar99_daily": expected_shortfall(dr, 0.99),
        "bootstrap_max_drawdown_p50": boot["p50"],
        "bootstrap_max_drawdown_p95": boot["p95"],
        "bootstrap_max_drawdown_p99": boot["p99"],
        "days": float(dr.size),
    }

"""Statistics of the validators: PSR / DSR, CIs, drawdown and tail measures (SYNTHETIC inputs)."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import numpy as np
import polars as pl
import pytest
from scipy import stats as sps

from quantlab.validation.measures import (
    EULER_GAMMA,
    annualised_sharpe,
    bootstrap_max_drawdown,
    daily_returns,
    deflated_sharpe,
    expected_max_sharpe,
    expected_shortfall,
    longest_underwater,
    max_drawdown,
    probabilistic_sharpe,
    sharpe_ci,
    tail_risk,
    worst_window_return,
)


def _equity(values: list[float], start: datetime | None = None) -> pl.DataFrame:
    t0 = start or datetime(2024, 1, 1, tzinfo=UTC)
    times = [t0 + timedelta(hours=i) for i in range(len(values))]
    return pl.DataFrame(
        {
            "open_time": times,
            "close_time": [t + timedelta(hours=1) for t in times],
            "equity": values,
        }
    ).with_columns(pl.col("open_time", "close_time").cast(pl.Datetime("us", "UTC")))


def test_daily_returns_use_last_bar_of_each_utc_day() -> None:
    eq = _equity([100.0] * 23 + [110.0] + [110.0] * 23 + [99.0])  # two days
    r = daily_returns(eq, 100.0)
    assert r == pytest.approx([0.10, -0.10])


def test_psr_hand_computed() -> None:
    # PSR = Phi((SR - SR*) sqrt(n-1) / sqrt(1 - g3 SR + (g4-1)/4 SR^2))
    sr, n, g3, g4 = 0.1, 251, -0.5, 6.0
    want = sps.norm.cdf(0.1 * math.sqrt(250) / math.sqrt(1 + 0.05 + 5 / 4 * 0.01))
    assert probabilistic_sharpe(sr, n, g3, g4, 0.0) == pytest.approx(want)


def test_expected_max_sharpe_formula_and_monotonicity() -> None:
    v = 0.004
    n = 100
    want = math.sqrt(v) * (
        (1 - EULER_GAMMA) * sps.norm.ppf(1 - 1 / n)
        + EULER_GAMMA * sps.norm.ppf(1 - 1 / (n * math.e))
    )
    assert expected_max_sharpe(n, v) == pytest.approx(want)
    assert expected_max_sharpe(1, v) == 0.0
    vals = [expected_max_sharpe(k, v) for k in (2, 10, 100, 1000)]
    assert vals == sorted(vals)


def test_deflated_sharpe_falls_with_more_trials() -> None:
    rng = np.random.default_rng(1)
    r = 0.002 + 0.02 * rng.standard_normal(400)  # SYNTHETIC daily returns with a small edge
    one = deflated_sharpe(r, 1)
    many = deflated_sharpe(r, 1000)
    assert one.dsr == pytest.approx(one.psr_zero)  # N = 1: no deflation
    assert one.dsr is not None and many.dsr is not None
    assert many.dsr < one.dsr
    assert many.sr0 > 0 and many.var_source == "null_approximation"
    with_trials = deflated_sharpe(r, 50, np.array([0.01, 0.05, -0.02, 0.03]))
    assert with_trials.var_source == "trials"


def test_sharpe_ci_is_seeded_and_brackets_estimate() -> None:
    rng = np.random.default_rng(3)
    r = 0.001 + 0.01 * rng.standard_normal(500)
    a = sharpe_ci(r, seed=7, n_boot=500)
    b = sharpe_ci(r, seed=7, n_boot=500)
    c = sharpe_ci(r, seed=8, n_boot=500)
    assert a == b and a != c
    s = annualised_sharpe(r)
    assert a[0] is not None and a[1] is not None and s is not None
    assert a[0] < s < a[1]


def test_drawdown_measures() -> None:
    v = np.array([110.0, 99.0, 88.0, 100.0, 120.0, 108.0])
    assert max_drawdown(v, 100.0) == pytest.approx(0.2)
    assert longest_underwater(v, 100.0) == 3  # 99, 88, 100 below the 110 peak
    r = np.array([0.1, -0.05, -0.05, 0.02, -0.2])
    assert worst_window_return(r, 2) == pytest.approx(1.02 * 0.8 - 1)
    assert expected_shortfall(np.arange(-10, 10, dtype=float) / 100, 0.9) == pytest.approx(-0.095)


def test_bootstrap_max_drawdown_reproducible_with_seed() -> None:
    rng = np.random.default_rng(4)
    r = 0.01 * rng.standard_normal(300)
    a = bootstrap_max_drawdown(r, seed=11, n_boot=300)
    assert a == bootstrap_max_drawdown(r, seed=11, n_boot=300)
    assert a != bootstrap_max_drawdown(r, seed=12, n_boot=300)
    assert a["p50"] is not None and a["p95"] is not None and a["p50"] <= a["p95"]


def test_tail_risk_keys_and_values() -> None:
    rng = np.random.default_rng(5)
    eq = 100_000 * np.cumprod(1 + 0.002 * rng.standard_normal(24 * 40))
    t = tail_risk(_equity(eq.tolist()), 100_000.0, seed=1)
    assert t["days"] == 40
    assert t["max_drawdown"] is not None and 0 <= t["max_drawdown"] < 1
    assert t["cvar95_daily"] is not None and t["worst_day_return"] is not None
    assert t["cvar95_daily"] >= t["worst_day_return"]
    assert t["max_drawdown_duration_bars"] >= t["max_drawdown_duration_days"]

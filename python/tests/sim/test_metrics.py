"""Performance metrics vs hand-computed values."""

from __future__ import annotations

import math

import numpy as np
import pytest

from quantlab.sim import bars_per_year, max_drawdown, performance_metrics


def test_bars_per_year_convention() -> None:
    assert bars_per_year(3600) == 8760
    assert bars_per_year(14400) == 2190


def test_hand_computed_metrics() -> None:
    eq = [110.0, 99.0, 108.9, 108.9]  # returns: +10%, -10%, +10%, 0
    m = performance_metrics(
        eq,
        100.0,
        3600,
        [12.0, -4.0, -2.0, 6.0],
        fees=1.0,
        slippage=0.5,
        funding=0.25,
        traded_notional=500.0,
        in_market=[True, True, False, False],
    )
    r = np.array([0.1, -0.1, 0.1, 0.0])
    assert m["net_return"] == pytest.approx(0.089)
    assert m["gross_return"] == pytest.approx((108.9 + 1.75) / 100 - 1)
    assert m["sharpe"] == pytest.approx(r.mean() / r.std(ddof=1) * math.sqrt(8760))
    dd = math.sqrt(np.mean(np.minimum(r, 0) ** 2))
    assert m["sortino"] == pytest.approx(r.mean() / dd * math.sqrt(8760))
    assert m["max_drawdown"] == pytest.approx(0.1)  # 110 -> 99
    assert m["win_rate"] == 0.5
    assert m["avg_win"] == 9.0 and m["avg_loss"] == -3.0
    assert m["expectancy"] == 3.0
    assert m["profit_factor"] == pytest.approx(18 / 6)
    assert m["exposure"] == 0.5
    assert m["turnover"] == pytest.approx(500 / np.mean(eq))
    years = 4 * 3600 / (365 * 86400)
    assert m["cagr"] == pytest.approx(1.089 ** (1 / years) - 1)
    assert m["trade_count"] == 4 and m["bars"] == 4
    assert m["fees_paid"] == 1.0 and m["funding_paid"] == 0.25


def test_undefined_metrics_are_null() -> None:
    m = performance_metrics(
        [100.0, 100.0],
        100.0,
        3600,
        [],
        fees=0,
        slippage=0,
        funding=0,
        traded_notional=0,
        in_market=[False, False],
    )
    assert m["sharpe"] is None and m["sortino"] is None and m["profit_factor"] is None
    assert m["win_rate"] is None and m["trade_count"] == 0 and m["max_drawdown"] == 0.0
    empty = performance_metrics(
        [], 100.0, 3600, [], fees=0, slippage=0, funding=0, traded_notional=0, in_market=[]
    )
    assert empty["bars"] == 0 and empty["net_return"] is None


def test_drawdown_includes_initial_peak() -> None:
    assert max_drawdown([90.0, 95.0], 100.0) == pytest.approx(0.1)

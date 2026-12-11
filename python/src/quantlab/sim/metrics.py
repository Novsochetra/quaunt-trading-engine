"""Performance metrics -> ``PerformanceMetrics`` contract payload.

Conventions (hand-computed checks in ``tests/sim/test_metrics.py``):

* Returns are fractions (0.05 = 5 %); money in quote currency (USDT).
* Per-bar returns ``r_i = E_i / E_{i-1} - 1`` of the mark-to-market equity at each bar close,
  ``E_0`` = initial capital. Missing bars are simply absent (no filled returns).
* ``bars_per_year B = 365 * 86400 / bar_seconds`` (8760 for 1h, 2190 for 4h): crypto trades
  24/7, same convention as Engine 01's volatility annualisation. Risk-free rate = 0.
* ``sharpe = mean(r) / std(r, ddof=1) * sqrt(B)``; ``sortino = mean(r) / DD * sqrt(B)`` with
  downside deviation ``DD = sqrt(mean(min(r, 0)^2))`` over *all* bars. Null if undefined.
* ``net_return = E_end / E_0 - 1``; ``gross_return = (E_end + fees + slippage + funding) / E_0 - 1``
  (before all costs; funding received counts as negative cost).
* ``cagr = (E_end / E_0) ** (1 / years) - 1`` with ``years = bars * bar_seconds / (365 * 86400)``.
* ``max_drawdown = max_i (1 - E_i / max_{j<=i} E_j)``, positive fraction, peak includes ``E_0``.
* Trade stats use round trips' **net** PnL (quote): ``win_rate`` = share with net > 0;
  ``avg_win`` / ``avg_loss`` = mean net PnL of winners / losers (avg_loss is negative);
  ``expectancy`` = mean net PnL per trade; ``profit_factor`` = gross profits / |gross losses|
  of net trade PnL (null when there are no losing trades).
* ``exposure`` = share of bars with a position at any point of the bar.
* ``turnover`` = traded notional / mean equity over the run (not annualised).
* ``fees_paid``, ``slippage_paid``, ``funding_paid`` (> 0 = paid) in quote.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

import numpy as np

SECONDS_PER_YEAR = 365 * 86_400


def bars_per_year(bar_seconds: float) -> float:
    return SECONDS_PER_YEAR / bar_seconds


def _f(x: float) -> float | None:
    return float(x) if math.isfinite(x) else None


def bar_returns(equity: Sequence[float] | np.ndarray, initial: float) -> np.ndarray:
    e = np.asarray(equity, dtype=float)
    prev = np.concatenate([[initial], e[:-1]])
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(prev > 0, e / prev - 1.0, np.nan)


def sharpe_ratio(returns: np.ndarray, bpy: float) -> float | None:
    r = returns[np.isfinite(returns)]
    if r.size < 2:
        return None
    sd = float(np.std(r, ddof=1))
    if sd <= 0:
        return None
    return _f(float(np.mean(r)) / sd * math.sqrt(bpy))


def sortino_ratio(returns: np.ndarray, bpy: float) -> float | None:
    r = returns[np.isfinite(returns)]
    if r.size < 2:
        return None
    dd = math.sqrt(float(np.mean(np.minimum(r, 0.0) ** 2)))
    if dd <= 0:
        return None
    return _f(float(np.mean(r)) / dd * math.sqrt(bpy))


def max_drawdown(equity: Sequence[float] | np.ndarray, initial: float) -> float | None:
    e = np.concatenate([[initial], np.asarray(equity, dtype=float)])
    if e.size == 0:
        return None
    peak = np.maximum.accumulate(e)
    with np.errstate(divide="ignore", invalid="ignore"):
        dd = np.where(peak > 0, 1.0 - e / peak, np.nan)
    return _f(float(np.nanmax(dd))) if np.isfinite(dd).any() else None


def performance_metrics(
    equity: Sequence[float] | np.ndarray,
    initial_capital: float,
    bar_seconds: float,
    trade_net_pnl: Sequence[float],
    *,
    fees: float,
    slippage: float,
    funding: float,
    traded_notional: float,
    in_market: Sequence[bool] | np.ndarray,
) -> dict[str, Any]:
    """``PerformanceMetrics`` payload from an equity curve (one value per bar close)."""
    e = np.asarray(equity, dtype=float)
    n = int(e.size)
    bpy = bars_per_year(bar_seconds)
    pnl = np.asarray(trade_net_pnl, dtype=float)
    out: dict[str, Any] = {
        "net_return": None,
        "gross_return": None,
        "cagr": None,
        "profit_factor": None,
        "max_drawdown": None,
        "sharpe": None,
        "sortino": None,
        "win_rate": None,
        "avg_win": None,
        "avg_loss": None,
        "expectancy": None,
        "exposure": None,
        "turnover": None,
        "fees_paid": float(fees),
        "slippage_paid": float(slippage),
        "funding_paid": float(funding),
        "trade_count": int(pnl.size),
        "bars": n,
    }
    if n == 0:
        return out
    end = float(e[-1])
    out["net_return"] = _f(end / initial_capital - 1)
    out["gross_return"] = _f((end + fees + slippage + funding) / initial_capital - 1)
    years = n * bar_seconds / SECONDS_PER_YEAR
    if end > 0 and years > 0:
        out["cagr"] = _f((end / initial_capital) ** (1 / years) - 1)
    r = bar_returns(e, initial_capital)
    out["sharpe"] = sharpe_ratio(r, bpy)
    out["sortino"] = sortino_ratio(r, bpy)
    out["max_drawdown"] = max_drawdown(e, initial_capital)
    im = np.asarray(in_market, dtype=bool)
    out["exposure"] = float(im.mean()) if im.size else None
    mean_eq = float(np.mean(e))
    out["turnover"] = _f(traded_notional / mean_eq) if mean_eq > 0 else None
    if pnl.size:
        wins, losses = pnl[pnl > 0], pnl[pnl <= 0]
        out["win_rate"] = float(wins.size / pnl.size)
        out["avg_win"] = float(wins.mean()) if wins.size else None
        out["avg_loss"] = float(losses.mean()) if losses.size else None
        out["expectancy"] = float(pnl.mean())
        loss_sum = float(-pnl[pnl < 0].sum())
        out["profit_factor"] = float(wins.sum()) / loss_sum if loss_sum > 0 else None
    return out


def metrics_from_simulator(sim: Any) -> dict[str, Any]:
    """``PerformanceMetrics`` payload for a finished :class:`~quantlab.sim.simulator.Simulator`."""
    curve = sim.equity_curve
    if not curve:
        return performance_metrics(
            [],
            float(sim.portfolio.initial_cash),
            3600.0,
            [],
            fees=0.0,
            slippage=0.0,
            funding=0.0,
            traded_notional=0.0,
            in_market=[],
        )
    bar_seconds = (curve[0].close_time - curve[0].open_time).total_seconds()
    p = sim.portfolio
    return performance_metrics(
        [float(pt.equity) for pt in curve],
        float(p.initial_cash),
        bar_seconds,
        [float(t.net_pnl) for t in p.trades],
        fees=float(p.fees_paid),
        slippage=float(p.slippage_paid),
        funding=float(p.funding_paid),
        traded_notional=float(p.traded_notional),
        in_market=[pt.in_market for pt in curve],
    )

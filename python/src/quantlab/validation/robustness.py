"""Cost & slippage stress, parameter sensitivity, regime robustness and period concentration.

* **Cost stress** (:func:`cost_stress`): for each multiplier ``m``, fees, base slippage, slippage
  model coefficients **and** funding rates are multiplied by ``m`` (combined stress, reported
  in ``ValidationReport.cost_stress``); a funding-only stress is reported as extra metrics
  (``stress.funding_x<m>.*``).
* **Parameter sensitivity** (:func:`parameter_sensitivity`): one-at-a-time neighbourhood of the
  chosen parameters - every numeric parameter times each factor (default x0.5, x0.75, x1.25,
  x1.5; integers rounded, >= 1). Summary: share of neighbours with a positive Sharpe and
  ``median(neighbour Sharpe) / chosen Sharpe``. A chosen point that is a sharp peak (neighbours
  collapse) fails - stability, not peak picking. Neighbours whose parameters are invalid for
  the implementation (the run raises) are recorded as ``None`` and excluded from the summary
  (count reported).
* **Regime robustness** (:func:`regime_metrics`): ``PerformanceMetrics`` per regime label (bars
  of that regime chained into a pseudo equity curve; trades by regime at entry), and
  ``max_pnl_share`` = largest regime's share of total net trade PnL (when total > 0).
* **Period concentration** (:func:`return_ex_best_month`): compounded daily return with the
  best calendar month removed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import numpy as np
import polars as pl

from quantlab.contracts.generated.strategy_specification_schema import StrategySpecification
from quantlab.sim import CostModel, performance_metrics
from quantlab.sim.metrics import bar_returns
from quantlab.strategy.backtest import BacktestError, BacktestResult, Engine, run_backtest
from quantlab.strategy.base import ParamValue
from quantlab.strategy.data import StrategyData
from quantlab.strategy.spec import SpecValidationError, spec_params
from quantlab.validation.dataops import scale_costs, scale_funding
from quantlab.validation.measures import daily_equity


def cost_stress(  # noqa: PLR0917
    spec: StrategySpecification,
    data: StrategyData,
    start: datetime,
    end: datetime,
    base_costs: CostModel,
    multipliers: Sequence[float],
    *,
    engine: Engine = "event_driven",
    overrides: Sequence[Mapping[str, Any]] = (),
) -> tuple[list[dict[str, Any]], dict[str, float | None]]:
    items: list[dict[str, Any]] = []
    extra: dict[str, float | None] = {}
    for m in sorted({1.0, *multipliers}):
        res = run_backtest(
            spec,
            scale_funding(data, m),
            start,
            end,
            engine=engine,
            costs=scale_costs(base_costs, m),
            overrides=overrides,
        )
        items.append({"multiplier": float(m), "metrics": res.metrics})
        tag = f"x{m:g}"
        for k in ("net_return", "sharpe", "profit_factor", "max_drawdown"):
            extra[f"stress.{tag}.{k}"] = res.metrics.get(k)
        if m != 1.0 and spec.instrument.market_type == "usdm_perp":
            f = run_backtest(
                spec,
                scale_funding(data, m),
                start,
                end,
                engine=engine,
                costs=base_costs,
                overrides=overrides,
            )
            extra[f"stress.funding_{tag}.net_return"] = f.metrics.get("net_return")
            extra[f"stress.funding_{tag}.sharpe"] = f.metrics.get("sharpe")
    return items, extra


@dataclass(frozen=True)
class Sensitivity:
    items: list[dict[str, Any]]  # ValidationReport.parameter_sensitivity
    chosen_sharpe: float | None
    share_positive: float | None
    median_ratio: float | None
    neighbours: int
    failed_neighbours: int

    def metrics(self) -> dict[str, float | None]:
        return {
            "sensitivity.chosen_sharpe": self.chosen_sharpe,
            "sensitivity.share_positive": self.share_positive,
            "sensitivity.median_ratio": self.median_ratio,
            "sensitivity.neighbours": float(self.neighbours),
            "sensitivity.failed_neighbours": float(self.failed_neighbours),
        }


def neighbour_values(value: ParamValue, factors: Sequence[float]) -> list[ParamValue]:
    if isinstance(value, bool) or not isinstance(value, int | float) or value == 0:
        return []
    out: list[ParamValue] = []
    for f in factors:
        v: ParamValue = max(1, round(value * f)) if isinstance(value, int) else float(value) * f
        if v != value and v not in out:
            out.append(v)
    return out


def parameter_sensitivity(
    spec: StrategySpecification,
    data: StrategyData,
    start: datetime,
    end: datetime,
    *,
    factors: Sequence[float] = (0.5, 0.75, 1.25, 1.5),
    engine: Engine = "event_driven",
    costs: CostModel | None = None,
    chosen: BacktestResult | None = None,
) -> Sensitivity:
    base = chosen or run_backtest(spec, data, start, end, engine=engine, costs=costs)
    chosen_sharpe = base.metrics.get("sharpe")
    items: list[dict[str, Any]] = []
    all_vals: list[float] = []
    failed = 0
    for name, value in spec_params(spec).items():
        vals = neighbour_values(value, factors)
        if not vals:
            continue
        results: list[float | None] = []
        for v in vals:
            ov = [
                {
                    "name": name,
                    "value": v,
                    "rationale": "validation sensitivity",
                    "research_ref": None,
                }
            ]
            try:
                r = run_backtest(spec, data, start, end, engine=engine, costs=costs, overrides=ov)
                s = r.metrics.get("sharpe")
            except (BacktestError, SpecValidationError, ValueError, ZeroDivisionError):
                s = None
            if s is None:
                failed += 1
            else:
                all_vals.append(float(s))
            results.append(None if s is None else float(s))
        items.append(
            {
                "parameter": name,
                "values": [value, *vals],
                "metric": "sharpe",
                "results": [chosen_sharpe, *results],
            }
        )
    share = float(np.mean([v > 0 for v in all_vals])) if all_vals else None
    ratio = None
    if all_vals and chosen_sharpe is not None and chosen_sharpe > 0:
        ratio = float(np.median(all_vals)) / float(chosen_sharpe)
    return Sensitivity(items, chosen_sharpe, share, ratio, len(all_vals) + failed, failed)


def regime_metrics(result: BacktestResult) -> tuple[list[dict[str, Any]], dict[str, float | None]]:
    eq = result.equity
    if eq.height == 0:
        return [], {"regime.max_pnl_share": None}
    r = bar_returns(eq["equity"].to_numpy(), result.initial_capital)
    labels = np.asarray([lab or "unknown" for lab in eq["regime_label"].to_list()], dtype=object)
    bar_s = (eq["close_time"][0] - eq["open_time"][0]).total_seconds()
    costs = {
        k: np.diff(np.concatenate([[0.0], eq[c].to_numpy()]))
        for k, c in (("fees", "fees_cum"), ("slippage", "slippage_cum"), ("funding", "funding_cum"))
    }
    in_mkt = eq["in_market"].to_numpy()
    by_trade: dict[str, list[float]] = {}
    for t in result.trades:
        by_trade.setdefault(str(t.meta.get("regime_label") or "unknown"), []).append(
            float(t.net_pnl)
        )
    items: list[dict[str, Any]] = []
    extra: dict[str, float | None] = {}
    for lab in sorted(set(labels.tolist()) | set(by_trade)):
        m = labels == lab
        rr = np.where(np.isfinite(r[m]), r[m], 0.0)
        pseudo = result.initial_capital * np.cumprod(1.0 + rr)
        met = performance_metrics(
            pseudo,
            result.initial_capital,
            bar_s,
            by_trade.get(lab, []),
            fees=float(costs["fees"][m].sum()),
            slippage=float(costs["slippage"][m].sum()),
            funding=float(costs["funding"][m].sum()),
            traded_notional=0.0,
            in_market=in_mkt[m],
        )
        met["turnover"] = None  # not attributable per regime
        items.append({"regime_label": lab, "metrics": met})
        extra[f"regime.{lab}.sharpe"] = met["sharpe"]
        extra[f"regime.{lab}.net_return"] = met["net_return"]
        extra[f"regime.{lab}.trade_pnl"] = float(sum(by_trade.get(lab, [])))
    pnl = {lab: sum(v) for lab, v in by_trade.items()}
    total = sum(pnl.values())
    extra["regime.max_pnl_share"] = max(pnl.values()) / total if pnl and total > 0 else None
    return items, extra


def return_ex_best_month(result: BacktestResult) -> float | None:
    de = daily_equity(result.equity)
    if de.height < 2:
        return None
    eq = de["equity"].to_numpy().astype(float)
    prev = np.concatenate([[result.initial_capital], eq[:-1]])
    r = eq / prev - 1.0
    months = [d.strftime("%Y-%m") for d in de["day"].to_list()]
    frame = pl.DataFrame({"month": months, "lr": np.log1p(r)})
    by = frame.group_by("month").agg(pl.col("lr").sum())
    if by.height < 2:
        return None
    best = by.sort("lr", descending=True)["month"][0]
    kept = frame.filter(pl.col("month") != best)["lr"].to_numpy()
    return float(np.expm1(kept.sum()))

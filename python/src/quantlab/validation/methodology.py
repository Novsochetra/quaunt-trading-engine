"""Backtest Methodology Validator.

* **Costs** (:func:`cost_violations`): taker fee > 0, slippage > 0 (every slippage model has the
  base ``slippage_bps`` term), funding included for USD-M perpetuals with funding data covering
  the window, and - when there were trades - fees and slippage actually charged. A zero-cost
  backtest therefore always fails the ``costs_modelled`` integrity gate.
* **Execution**: next-bar execution is checked on the fills
  (:func:`quantlab.validation.leakage.execution_timing_check`); the engine must be the
  ``event_driven`` reference engine for the report's metrics (:func:`engine_violation`).
* **Multiple testing** (:func:`multiple_testing`): the number of parameter sets tried ``N``
  must be disclosed (``StrategyCandidate.parameter_trials`` or Engine 05's trial log); the
  in-sample Sharpe is then deflated with the Deflated Sharpe Ratio
  (:func:`quantlab.validation.measures.deflated_sharpe`) on daily net returns. When Engine 05's
  trial Sharpes are available their variance is used for ``V[SR]``.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

from quantlab.contracts.generated.strategy_specification_schema import StrategySpecification
from quantlab.sim import CostModel
from quantlab.strategy.backtest import BacktestResult
from quantlab.validation.measures import (
    DAYS_PER_YEAR,
    DeflatedSharpe,
    daily_returns,
    deflated_sharpe,
)


def cost_violations(
    spec: StrategySpecification, costs: CostModel, result: BacktestResult
) -> list[str]:
    out: list[str] = []
    if not costs.taker_fee_bps > 0:
        out.append(f"taker fee {costs.taker_fee_bps} bps (must be > 0)")
    if not costs.slippage_bps > 0:
        out.append(f"slippage {costs.slippage_bps} bps (must be > 0)")
    perp = spec.instrument.market_type == "usdm_perp"
    if perp and not costs.include_funding:
        out.append("perpetual without funding costs")
    if perp and costs.include_funding and result.diagnostics.get("funding_gap_warning"):
        out.append(str(result.diagnostics["funding_gap_warning"]))
    m = result.metrics
    if int(m.get("trade_count") or 0) > 0:
        if not (m.get("fees_paid") or 0) > 0:
            out.append("trades without fees charged")
        if not (m.get("slippage_paid") or 0) > 0:
            out.append("trades without slippage charged")
    return out


def engine_violation(result: BacktestResult) -> str | None:
    if result.engine != "event_driven":
        return (
            f"report metrics must come from the event_driven reference engine, not {result.engine}"
        )
    return None


@dataclass(frozen=True)
class MultipleTesting:
    n_trials: int | None  # None = not disclosed
    source: str
    deflated: DeflatedSharpe

    def metrics(self, prefix: str) -> dict[str, float | None]:
        d = self.deflated
        return {
            f"{prefix}.deflated_sharpe": d.dsr if self.n_trials is not None else None,
            f"{prefix}.psr_zero": d.psr_zero,
            f"{prefix}.daily_sharpe_annualised": d.sharpe_annualised,
            f"{prefix}.dsr_benchmark_sharpe_annualised": d.sr0_annualised,
            f"{prefix}.daily_skew": d.skew,
            f"{prefix}.daily_kurtosis": d.kurtosis,
            f"{prefix}.daily_obs": float(d.n_obs),
            "methodology.trials_disclosed": 1.0 if self.n_trials is not None else 0.0,
            "methodology.parameter_trials": None if self.n_trials is None else float(self.n_trials),
        }


def multiple_testing(
    result: BacktestResult,
    n_trials: int | None,
    source: str,
    trial_sharpes_annualised: Sequence[float] | None = None,
) -> MultipleTesting:
    """DSR of the daily net returns of ``result``. ``trial_sharpes_annualised`` (Engine 05's
    trial Sharpes, annualised) are converted to daily: ``SR_daily = SR_ann / sqrt(365)``."""
    r = daily_returns(result.equity, result.initial_capital)
    ts = None
    if trial_sharpes_annualised:
        arr = np.asarray([x for x in trial_sharpes_annualised if x is not None], dtype=float)
        ts = arr / math.sqrt(DAYS_PER_YEAR) if arr.size else None
    dsr = deflated_sharpe(r, n_trials or 1, ts)
    return MultipleTesting(n_trials, source, dsr)


def describe(mt: MultipleTesting) -> dict[str, Any]:
    d = mt.deflated
    return {
        "n_trials": mt.n_trials,
        "source": mt.source,
        "variance_source": d.var_source,
        "daily_sharpe": d.sharpe,
        "sr0_daily": d.sr0,
        "dsr": d.dsr,
        "psr_zero": d.psr_zero,
        "formula": "DSR = PSR(SR0), SR0 = sqrt(V)*((1-g)*Phi^-1(1-1/N) + g*Phi^-1(1-1/(N e)))",
    }

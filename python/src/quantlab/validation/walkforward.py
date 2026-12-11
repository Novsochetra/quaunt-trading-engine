"""Walk-Forward Validator with embargo and purging.

Folds are defined on the actual bar sequence of ``[range_start, range_end)`` (gaps are not
filled): fold ``k`` trains on ``train_bars`` bars (rolling; or every bar from the range start
when ``anchored``), skips ``embargo_bars`` bars, then tests on the next ``test_bars`` bars;
folds advance by ``step_bars``.

Parameter selection (optional :data:`ParameterSelector`, e.g. :func:`grid_selector`) is called
with data **truncated at the train end** (:func:`~quantlab.validation.dataops.truncate_data`),
so it physically cannot see the embargo or test bars. Purging: every selection backtest closes
open positions at the train end (``end_of_data``), so no training label (trade) extends into
the embargo/test period; the embargo removes serial dependence between the last training bars
and the first test bars. Each test fold is an independent backtest that starts flat.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import numpy as np

from quantlab.common.timeutils import ensure_utc, interval_delta, to_iso_z
from quantlab.contracts.generated.strategy_specification_schema import StrategySpecification
from quantlab.sim import CostModel
from quantlab.strategy.backtest import BacktestError, Engine, run_backtest
from quantlab.strategy.base import ParamValue
from quantlab.strategy.data import StrategyData
from quantlab.validation.dataops import truncate_data
from quantlab.validation.measures import annualised_sharpe, daily_returns

Override = dict[str, Any]
ParameterSelector = Callable[
    [StrategySpecification, StrategyData, datetime, datetime], list[Override]
]


@dataclass(frozen=True)
class WalkForwardConfig:
    train_bars: int
    test_bars: int
    step_bars: int
    embargo_bars: int = 0
    anchored: bool = False


@dataclass(frozen=True)
class Fold:
    index: int
    train_start: datetime
    train_end: datetime  # exclusive (close of the last train bar)
    test_start: datetime
    test_end: datetime  # exclusive


def make_folds(
    open_times: Sequence[datetime], timeframe: str, cfg: WalkForwardConfig
) -> list[Fold]:
    if min(cfg.train_bars, cfg.test_bars, cfg.step_bars) < 1 or cfg.embargo_bars < 0:
        raise ValueError("train/test/step bars must be >= 1 and embargo >= 0")
    bar = interval_delta(timeframe)
    t = list(open_times)
    n = len(t)
    folds: list[Fold] = []
    k = 0
    while True:
        train_hi = k * cfg.step_bars + cfg.train_bars
        train_lo = 0 if cfg.anchored else k * cfg.step_bars
        test_lo = train_hi + cfg.embargo_bars
        test_hi = test_lo + cfg.test_bars
        if test_hi > n:
            break
        folds.append(Fold(k, t[train_lo], t[train_hi - 1] + bar, t[test_lo], t[test_hi - 1] + bar))
        k += 1
    return folds


@dataclass
class FoldResult:
    fold: Fold
    overrides: list[Override]
    metrics: dict[str, Any]
    daily: np.ndarray
    selection_data_end: datetime | None = None


@dataclass
class WalkForwardResult:
    folds: list[FoldResult] = field(default_factory=list)

    def report_items(self) -> list[dict[str, Any]]:
        return [
            {
                "fold": f.fold.index,
                "train": {"start": to_iso_z(f.fold.train_start), "end": to_iso_z(f.fold.train_end)},
                "test": {"start": to_iso_z(f.fold.test_start), "end": to_iso_z(f.fold.test_end)},
                "metrics": f.metrics,
            }
            for f in self.folds
        ]

    def metrics(self) -> dict[str, float | None]:
        n = len(self.folds)
        rets = [f.metrics.get("net_return") for f in self.folds]
        dds = [f.metrics.get("max_drawdown") for f in self.folds]
        agg = np.concatenate([f.daily for f in self.folds]) if n else np.empty(0)
        out: dict[str, float | None] = {
            "wf.folds": float(n),
            "wf.trade_count": float(
                sum(int(f.metrics.get("trade_count") or 0) for f in self.folds)
            ),
            "wf.positive_fold_share": (
                float(np.mean([r is not None and r > 0 for r in rets])) if n else None
            ),
            "wf.aggregate_sharpe": annualised_sharpe(agg),
            "wf.worst_fold_max_drawdown": max((d for d in dds if d is not None), default=None),
            "wf.median_fold_sharpe": (
                float(
                    np.median(
                        [s for s in (f.metrics.get("sharpe") for f in self.folds) if s is not None]
                    )
                )
                if any(f.metrics.get("sharpe") is not None for f in self.folds)
                else None
            ),
        }
        for f in self.folds:
            out[f"wf.fold{f.fold.index}.net_return"] = f.metrics.get("net_return")
            out[f"wf.fold{f.fold.index}.sharpe"] = f.metrics.get("sharpe")
        return out


def walk_forward(
    spec: StrategySpecification,
    data: StrategyData,
    range_start: datetime,
    range_end: datetime,
    cfg: WalkForwardConfig,
    *,
    selector: ParameterSelector | None = None,
    engine: Engine = "event_driven",
    costs: CostModel | None = None,
) -> WalkForwardResult:
    rs, re_ = ensure_utc(range_start), ensure_utc(range_end)
    bars = data.candles.filter(
        (data.candles["open_time"] >= rs) & (data.candles["close_time"] <= re_)
    )["open_time"].to_list()
    out = WalkForwardResult()
    for fold in make_folds(bars, spec.timeframe, cfg):
        overrides: list[Override] = []
        sel_end = None
        if selector is not None:
            train_data = truncate_data(data, fold.train_end)
            sel_end = train_data.candles["close_time"].max()
            overrides = selector(spec, train_data, fold.train_start, fold.train_end)
        res = run_backtest(
            spec,
            truncate_data(data, fold.test_end),
            fold.test_start,
            fold.test_end,
            engine=engine,
            costs=costs,
            overrides=overrides,
        )
        out.folds.append(
            FoldResult(
                fold,
                overrides,
                res.metrics,
                daily_returns(res.equity, res.initial_capital),
                sel_end if isinstance(sel_end, datetime) else None,
            )
        )
    return out


def grid_selector(
    space: Mapping[str, Sequence[ParamValue]],
    *,
    objective: str = "sharpe",
    engine: Engine = "vectorized",
    costs: CostModel | None = None,
) -> ParameterSelector:
    """Train-only grid search: the parameter set maximising ``objective`` on the train window."""
    names = sorted(space)
    grid = [
        dict(zip(names, combo, strict=True))
        for combo in itertools.product(*(space[n] for n in names))
    ]

    def select(
        spec: StrategySpecification, train: StrategyData, start: datetime, end: datetime
    ) -> list[Override]:
        best: tuple[float, list[Override]] | None = None
        for point in grid:
            ov = [
                {
                    "name": k,
                    "value": v,
                    "rationale": "walk-forward train-only selection",
                    "research_ref": None,
                }
                for k, v in point.items()
            ]
            try:
                m = run_backtest(
                    spec, train, start, end, engine=engine, costs=costs, overrides=ov
                ).metrics
            except BacktestError:
                continue
            val = m.get(objective)
            if val is not None and (best is None or float(val) > best[0]):
                best = (float(val), ov)
        return [] if best is None else best[1]

    return select

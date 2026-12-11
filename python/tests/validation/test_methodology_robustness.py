"""Methodology validator, overfitting detection, cost stress, sensitivity, regimes, walk-forward
and reproducibility - all on SYNTHETIC data and SYNTHETIC test strategies."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import numpy as np
import pytest

from quantlab.sim import CostModel
from quantlab.strategy.backtest import run_backtest
from quantlab.strategy.data import StrategyData
from quantlab.validation import methodology, robustness
from quantlab.validation.dataops import scale_costs
from quantlab.validation.runner import ValidationInputs, make_request, validate
from quantlab.validation.walkforward import (
    WalkForwardConfig,
    grid_selector,
    make_folds,
    walk_forward,
)
from tests.validation.synthetic import (
    ZERO_COSTS,
    hours,
    make_spec,
    strategy_data,
    synthetic_candles,
)

SMA = {"fast_bars": 12, "slow_bars": 48, "exposure": 0.5}


@pytest.fixture(scope="module")
def trend_data() -> StrategyData:
    return strategy_data(synthetic_candles(3000, 21, trend_len=300))


@pytest.fixture(scope="module")
def noise_data() -> StrategyData:
    return strategy_data(synthetic_candles(4000, 5, vol=0.01))


def _run(spec: Any, data: StrategyData, stage: str, **kw: Any) -> Any:
    req = make_request(
        spec,
        data.dataset_refs,
        stage,
        (hours(100), hours(1800)),
        (hours(1800), hours(2990)),
        walk_forward=kw.pop("wf", None),
        random_seed=kw.pop("seed", 1729),
    )
    return validate(
        ValidationInputs(
            req, spec, data, n_trials=kw.pop("n_trials", 1), trials_source="test", **kw
        )
    )


# ---- methodology -------------------------------------------------------------------------
def test_zero_cost_backtest_fails_methodology(trend_data: StrategyData) -> None:
    spec = make_spec("SYN-020", "SynSmaTrend", SMA, costs=ZERO_COSTS)
    out = _run(spec, trend_data, "exploratory_backtest")
    by = {g.gate: g for g in out.gates}
    assert not by["costs_modelled"].passed and (by["costs_modelled"].value or 0) >= 2
    assert out.report.decision == "fail"
    assert any("taker fee" in v for v in out.details["cost_violations"])


def test_perpetual_without_funding_is_a_violation(trend_data: StrategyData) -> None:
    spec = make_spec("SYN-021", "SynSmaTrend", SMA)
    no_funding = CostModel.from_assumptions(
        {**spec.cost_assumptions.model_dump(mode="json"), "include_funding": False}
    )
    res = run_backtest(spec, trend_data, hours(100), hours(1800), costs=no_funding)
    assert "perpetual without funding costs" in methodology.cost_violations(spec, no_funding, res)
    vec = run_backtest(spec, trend_data, hours(100), hours(1800), engine="vectorized")
    assert methodology.engine_violation(vec) is not None


def test_undisclosed_trials_fail_methodology(trend_data: StrategyData) -> None:
    spec = make_spec("SYN-022", "SynSmaTrend", SMA)
    req = make_request(
        spec,
        trend_data.dataset_refs,
        "methodology_review",
        (hours(100), hours(1800)),
        (hours(1800), hours(2990)),
    )
    out = validate(ValidationInputs(req, spec, trend_data))  # n_trials None
    by = {g.gate: g for g in out.gates}
    assert not by["parameter_trials_disclosed"].passed
    assert by["is_deflated_sharpe"].value is None
    assert out.report.decision == "fail"


def test_overfit_strategy_fails_deflated_sharpe_and_sensitivity(noise_data: StrategyData) -> None:
    """In-sample search over 69 parameter sets on pure noise: the winner looks good in-sample
    but must fail the multiple-testing (DSR) and parameter-stability gates."""
    trials: list[float] = []
    best: tuple[float, int, int] | None = None
    for h in range(1, 24):
        for hold in (1, 2, 3):
            spec = make_spec("SYN-023", "SynHourSeasonal", {"entry_hour": h, "hold_bars": hold})
            m = run_backtest(spec, noise_data, hours(100), hours(1800), engine="vectorized").metrics
            trials.append(m["sharpe"])
            if best is None or m["sharpe"] > best[0]:
                best = (m["sharpe"], h, hold)
    assert best is not None and best[0] > 1.0  # attractive-looking in-sample Sharpe
    spec = make_spec("SYN-023", "SynHourSeasonal", {"entry_hour": best[1], "hold_bars": best[2]})
    out = _run(
        spec, noise_data, "out_of_sample_validation", n_trials=len(trials), trial_sharpes=trials
    )
    by = {g.gate: g for g in out.gates}
    assert by["is_net_sharpe_positive"].passed
    assert not by["is_deflated_sharpe"].passed
    assert not (by["param_neighbours_positive"].passed and by["param_neighbour_stability"].passed)
    assert out.report.decision == "fail"
    # disclosing only one trial would have deflated far less
    one = methodology.multiple_testing(
        run_backtest(spec, noise_data, hours(100), hours(1800)), 1, "x"
    )
    assert (one.deflated.dsr or 0) > (out.metrics["is.deflated_sharpe"] or 0)


# ---- stress / sensitivity / regimes -------------------------------------------------------
def test_cost_stress_is_monotone_and_includes_2x(trend_data: StrategyData) -> None:
    spec = make_spec("SYN-024", "SynSmaTrend", SMA)
    base = CostModel.from_assumptions(spec.cost_assumptions)
    items, extra = robustness.cost_stress(
        spec, trend_data, hours(1800), hours(2990), base, [1.5, 3.0, 2.0]
    )
    mults = [i["multiplier"] for i in items]
    assert mults == [1.0, 1.5, 2.0, 3.0]
    rets = [i["metrics"]["net_return"] for i in items]
    fees = [i["metrics"]["fees_paid"] for i in items]
    assert rets == sorted(rets, reverse=True)
    assert fees[2] > fees[0]
    assert "stress.x2.net_return" in extra and "stress.funding_x2.net_return" in extra
    s = scale_costs(base, 2.0)
    assert s.taker_fee_bps == 2 * base.taker_fee_bps and s.slippage_bps == 2 * base.slippage_bps


def test_parameter_sensitivity_on_stable_strategy(trend_data: StrategyData) -> None:
    spec = make_spec("SYN-025", "SynSmaTrend", SMA)
    sens = robustness.parameter_sensitivity(spec, trend_data, hours(100), hours(1800))
    names = [i["parameter"] for i in sens.items]
    assert names == ["fast_bars", "slow_bars", "exposure"]
    assert all(len(i["values"]) == len(i["results"]) for i in sens.items)
    assert sens.share_positive is not None and sens.share_positive >= 0.6
    assert robustness.neighbour_values(48, (0.5, 1.5)) == [24, 72]
    assert robustness.neighbour_values(True, (0.5,)) == []


def test_regime_metrics_and_period_concentration(trend_data: StrategyData) -> None:
    spec = make_spec("SYN-026", "SynSmaTrend", SMA)
    res = run_backtest(spec, trend_data, hours(100), hours(2990))
    items, extra = robustness.regime_metrics(res)
    labels = {i["regime_label"] for i in items}
    assert {"bullish_low_vol", "bearish_high_vol", "sideways_low_vol"} <= labels
    assert sum(i["metrics"]["bars"] for i in items) == res.equity.height
    share = extra["regime.max_pnl_share"]
    assert share is None or share > 0
    assert robustness.return_ex_best_month(res) is not None


# ---- walk-forward -------------------------------------------------------------------------
def test_fold_construction_rolling_anchored_embargo() -> None:
    times = [hours(i) for i in range(100)]
    rolling = make_folds(times, "1h", WalkForwardConfig(40, 20, 20, embargo_bars=5))
    assert [(f.train_start, f.train_end, f.test_start, f.test_end) for f in rolling] == [
        (hours(0), hours(40), hours(45), hours(65)),
        (hours(20), hours(60), hours(65), hours(85)),
    ]
    anchored = make_folds(times, "1h", WalkForwardConfig(40, 20, 20, embargo_bars=5, anchored=True))
    assert all(f.train_start == hours(0) for f in anchored)
    for f in rolling + anchored:
        assert f.train_end <= f.test_start - (hours(5) - hours(0))  # embargo gap
    with pytest.raises(ValueError):
        make_folds(times, "1h", WalkForwardConfig(0, 1, 1))


def test_selector_only_sees_train_data(trend_data: StrategyData) -> None:
    spec = make_spec("SYN-027", "SynSmaTrend", SMA)
    seen: list[tuple[datetime, datetime]] = []

    def spy(s: Any, train: StrategyData, start: datetime, end: datetime) -> list[dict[str, Any]]:
        latest = train.candles["close_time"].max()
        assert isinstance(latest, datetime)
        seen.append((latest, end))
        return []

    wf = walk_forward(
        spec,
        trend_data,
        hours(100),
        hours(2990),
        WalkForwardConfig(800, 400, 400, 24),
        selector=spy,
    )
    assert len(wf.folds) >= 4 and len(seen) == len(wf.folds)
    for (latest, train_end), f in zip(seen, wf.folds, strict=True):
        assert latest <= train_end == f.fold.train_end
        assert f.fold.test_start >= train_end
    m = wf.metrics()
    assert m["wf.folds"] == len(wf.folds) and m["wf.positive_fold_share"] is not None


def test_grid_selector_picks_on_train_only(trend_data: StrategyData) -> None:
    spec = make_spec("SYN-028", "SynSmaTrend", SMA)
    sel = grid_selector({"fast_bars": [6, 12], "slow_bars": [48]})
    wf = walk_forward(
        spec,
        trend_data,
        hours(100),
        hours(2990),
        WalkForwardConfig(800, 400, 400, 24),
        selector=sel,
    )
    for f in wf.folds:
        assert {o["name"] for o in f.overrides} == {"fast_bars", "slow_bars"}
        assert f.selection_data_end is not None and f.selection_data_end <= f.fold.train_end


# ---- full report + reproducibility --------------------------------------------------------
def test_full_report_is_reproducible_with_seed(trend_data: StrategyData) -> None:
    spec = make_spec("SYN-029", "SynSmaTrend", SMA)
    wf = WalkForwardConfig(800, 400, 400, 24)
    a = _run(spec, trend_data, "walk_forward_validation", wf=wf, seed=99)
    b = _run(spec, trend_data, "walk_forward_validation", wf=wf, seed=99)
    c = _run(spec, trend_data, "walk_forward_validation", wf=wf, seed=100)
    assert a.metrics == b.metrics
    assert [g.payload() for g in a.gates] == [g.payload() for g in b.gates]
    assert a.report.random_seed == 99 and a.report.gate_policy is not None
    assert (
        a.metrics["oos.bootstrap_max_drawdown_p95"] != c.metrics["oos.bootstrap_max_drawdown_p95"]
    )
    rep = a.report
    assert rep.out_of_sample_metrics is not None and len(rep.walk_forward_folds) >= 4
    assert len(rep.cost_stress) >= 4 and rep.parameter_sensitivity and rep.regime_breakdown
    assert {c.gate for c in rep.leakage_checks} >= {
        "future_perturbation_features",
        "future_perturbation_decisions",
        "feature_warmup",
        "next_bar_execution_is",
        "next_bar_execution_oos",
        "is_oos_disjoint",
        "dataset_hashes_verified",
    }
    for g in rep.gates:
        assert g.comparator is not None and g.threshold is not None and g.metric
    assert np.isfinite(a.metrics["oos.sharpe"] or 0.0)


def test_methodology_stage_never_touches_oos_data(trend_data: StrategyData) -> None:
    """Before OOS validation the OOS period is cut off: perturbing it changes nothing."""
    from quantlab.validation.dataops import perturb_future  # noqa: PLC0415

    spec = make_spec("SYN-030", "SynSmaTrend", SMA)
    a = _run(spec, trend_data, "methodology_review")
    b = _run(spec, perturb_future(trend_data, hours(1800), seed=1), "methodology_review")
    assert a.metrics == b.metrics
    assert a.report.out_of_sample_metrics is None

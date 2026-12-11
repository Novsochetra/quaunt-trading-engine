"""Data Leakage Checker on SYNTHETIC data, incl. a deliberately leaky strategy that MUST be caught."""

from __future__ import annotations

import dataclasses
from datetime import timedelta

import polars as pl
import pytest

from quantlab.strategy.backtest import run_backtest
from quantlab.validation import leakage
from quantlab.validation.dataops import perturb_future, truncate_data
from quantlab.validation.runner import ValidationInputs, make_request, validate
from tests.validation.synthetic import (
    hours,
    make_spec,
    strategy_data,
    synthetic_candles,
)

SMA = {"fast_bars": 12, "slow_bars": 48, "exposure": 0.5}


@pytest.fixture(scope="module")
def data():  # type: ignore[no-untyped-def]
    return strategy_data(synthetic_candles(2500, 21, trend_len=300))


def test_leaky_strategy_is_caught_and_fails(data) -> None:  # type: ignore[no-untyped-def]
    spec = make_spec("SYN-010", "SynLeakyNextClose", {"exposure": 0.5})
    # it looks spectacular in-sample ...
    res = run_backtest(spec, data, hours(100), hours(1500))
    assert res.metrics["sharpe"] > 5
    # ... but the perturbation test sees that it reads the future
    checks = leakage.future_perturbation_check(spec, data, hours(100), hours(1500), seed=3)
    by = {c.gate: c for c in checks}
    assert not by["future_perturbation_features"].passed
    assert by["future_perturbation_features"].value and by["future_perturbation_features"].value > 0
    assert "next_ret" in (by["future_perturbation_features"].details or "")
    assert not by["future_perturbation_decisions"].passed
    req = make_request(
        spec,
        data.dataset_refs,
        "methodology_review",
        (hours(100), hours(1500)),
        (hours(1500), hours(2490)),
    )
    out = validate(ValidationInputs(req, spec, data, n_trials=1, trials_source="test"))
    assert out.report.decision == "fail"
    assert {g.gate for g in out.gates if not g.passed} >= {"no_blocking_leakage"}


def test_honest_strategy_passes_perturbation(data) -> None:  # type: ignore[no-untyped-def]
    spec = make_spec("SYN-011", "SynSmaTrend", SMA)
    checks = leakage.future_perturbation_check(
        spec, data, hours(100), hours(2400), seed=3, n_cuts=4
    )
    assert all(c.passed for c in checks), [c.details for c in checks]


def test_perturbation_with_engine04_regime_recompute(data) -> None:  # type: ignore[no-untyped-def]
    spec = make_spec("SYN-011", "SynSmaTrend", SMA)
    checks = leakage.future_perturbation_check(
        spec, data, hours(300), hours(2400), seed=5, regime_from_engine04=True
    )
    assert all(c.passed for c in checks), [c.details for c in checks]
    assert "Engine 04" in (checks[0].details or "")


def test_perturb_future_leaves_the_past_untouched(data) -> None:  # type: ignore[no-untyped-def]
    cut = hours(1000)
    p = perturb_future(data, cut, seed=1)
    past = pl.col("close_time") <= cut
    assert p.candles.filter(past).equals(data.candles.filter(past))
    assert not p.candles.filter(~past)["close"].equals(data.candles.filter(~past)["close"])
    assert data.funding is not None and p.funding is not None
    f_after = pl.col("funding_time") > cut
    assert (
        p.funding.filter(f_after)["funding_rate"]
        == -3 * data.funding.filter(f_after)["funding_rate"]
    ).all()
    assert data.regime is not None and p.regime is not None
    assert p.regime.filter(past).equals(data.regime.filter(past))
    assert (
        p.regime.filter(~past)["regime_label"] != data.regime.filter(~past)["regime_label"]
    ).all()


def test_truncate_data_drops_later_observations(data) -> None:  # type: ignore[no-untyped-def]
    t = truncate_data(data, hours(800))
    assert t.candles["close_time"].max() == hours(800)
    assert t.funding is not None and t.funding["funding_time"].max() <= hours(800)
    assert t.regime is not None and t.regime["close_time"].max() <= hours(800)


def test_execution_on_signal_bar_is_detected(data) -> None:  # type: ignore[no-untyped-def]
    spec = make_spec("SYN-011", "SynSmaTrend", SMA)
    res = run_backtest(spec, data, hours(100), hours(1500))
    ok = leakage.execution_timing_check(res)
    assert ok.passed and ok.value == 0
    # doctor one fill to happen one bar BEFORE its signal bar closed (same-bar execution)
    t0 = res.trades[0]
    bad = dataclasses.replace(t0, entry_time=t0.entry_time - timedelta(hours=1))
    doctored = dataclasses.replace(res, trades=[bad, *res.trades[1:]])
    chk = leakage.execution_timing_check(doctored)
    assert not chk.passed and (chk.value or 0) >= 1


def test_warmup_check(data) -> None:  # type: ignore[no-untyped-def]
    spec = make_spec("SYN-011", "SynSmaTrend", SMA)
    assert leakage.warmup_check(spec, data, hours(100)).passed
    early = leakage.warmup_check(spec, data, hours(10))  # slow SMA needs 48 bars
    assert not early.passed and early.value is not None and early.value < 0


def test_split_checks() -> None:
    is_w, oos_w = (hours(0), hours(1000)), (hours(1000), hours(2000))
    ok = leakage.split_checks(is_w, oos_w, leakage.SplitContext())
    assert all(c.passed for c in ok)
    overlap = leakage.split_checks((hours(0), hours(1100)), oos_w, leakage.SplitContext())
    assert not overlap[0].passed and overlap[0].blocking
    ctx = leakage.SplitContext(
        declared=(hours(1200), hours(2000)),
        selection_windows=(("param search", (hours(0), hours(1500))),),
        exploration_windows=(("exploration run", (hours(0), hours(2000))),),
        prior_oos_windows=(("1.0.0", (hours(1500), hours(1800))),),
    )
    by = {c.gate: c for c in leakage.split_checks(is_w, oos_w, ctx)}
    assert not by["split_predeclared"].passed
    assert not by["oos_disjoint_from_parameter_selection"].passed
    assert not by["oos_not_reused_by_other_version"].passed
    seen = by["oos_not_viewed_in_exploration"]
    assert not seen.passed and not seen.blocking  # warning only
    assert leakage.blocking_count(list(by.values())) == 3


def test_dataset_check() -> None:
    ref = {"dataset_id": "a", "dataset_version": 1, "content_hash": "1" * 64, "uri": "x"}
    assert leakage.dataset_check([ref], [ref], lambda r: True).passed
    assert not leakage.dataset_check([ref], [ref], lambda r: False).passed
    other = {**ref, "dataset_version": 2}
    unpinned = leakage.dataset_check([ref], [ref, other], None)
    assert not unpinned.passed and unpinned.value == 1

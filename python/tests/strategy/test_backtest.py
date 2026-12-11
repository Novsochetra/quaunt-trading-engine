"""Backtest behaviour on SYNTHETIC data: costs, determinism, windows, contracts."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import polars as pl
import pytest

from quantlab.contracts import to_payload
from quantlab.sim import CostModel
from quantlab.strategy.backtest import BacktestError, run_backtest
from quantlab.strategy.base import PositionView
from quantlab.strategy.data import StrategyData
from quantlab.strategy.runs import regime_breakdown, trade_outcomes
from quantlab.strategy.signals import feature_refs_of, latest_signal, signal_from_record
from quantlab.strategy.spec import builtin_spec, load_impl
from tests.strategy.synthetic import START, synthetic_data

S, E = START + timedelta(days=30), START + timedelta(hours=2500)
ZERO = CostModel(0.0, 0.0, "fixed_bps", 0.0, False)


@pytest.fixture(scope="module")
def data() -> StrategyData:
    return synthetic_data(2500, seed=5)


@pytest.mark.parametrize("engine", ["vectorized", "event_driven"])
def test_zero_costs_gross_equals_net(data: StrategyData, engine: str) -> None:
    r = run_backtest(builtin_spec("BTC-003"), data, S, E, engine=engine, costs=ZERO)  # type: ignore[arg-type]
    m = r.metrics
    assert m["fees_paid"] == 0 and m["slippage_paid"] == 0 and m["funding_paid"] == 0
    assert m["gross_return"] == pytest.approx(m["net_return"])


@pytest.mark.parametrize("engine", ["vectorized", "event_driven"])
def test_costs_reduce_returns_and_reconcile(data: StrategyData, engine: str) -> None:
    spec = builtin_spec("BTC-003")
    base = run_backtest(spec, data, S, E, engine=engine, costs=ZERO)  # type: ignore[arg-type]
    costly = run_backtest(
        spec, data, S, E, engine=engine, costs=CostModel(10.0, 2.0, "fixed_bps", 5.0, True)
    )  # type: ignore[arg-type]
    m = costly.metrics
    assert m["net_return"] < base.metrics["net_return"]
    assert m["gross_return"] == pytest.approx(
        m["net_return"] + (m["fees_paid"] + m["slippage_paid"] + m["funding_paid"]) / 100_000
    )
    eq = costly.equity
    # equity = cash + position * close at every bar
    diff = (eq["cash"] + eq["position"] * eq["close"] - eq["equity"]).abs().max()
    assert diff is not None and float(diff) < 1e-6  # type: ignore[arg-type]
    # sum of trade net PnL = equity change (flat at the end)
    total = sum(float(t.net_pnl) for t in costly.trades)
    assert total == pytest.approx(eq["equity"][-1] - 100_000, abs=1e-6)
    for t in costly.trades:
        assert float(t.gross_pnl) == pytest.approx(
            float(t.net_pnl + t.fees + t.slippage + t.funding), abs=1e-6
        )
    assert m["trade_count"] == len(costly.trades)


def test_funding_toggle_and_sign(data: StrategyData) -> None:
    spec = builtin_spec("BENCH-001")  # long all the time, synthetic funding +1bp / 8h
    on = run_backtest(spec, data, S, E, costs=CostModel(0.0, 0.0, "fixed_bps", 0.0, True))
    off = run_backtest(spec, data, S, E, costs=ZERO)
    assert on.metrics["funding_paid"] > 0 and off.metrics["funding_paid"] == 0
    assert on.metrics["net_return"] < off.metrics["net_return"]
    neg = synthetic_data(2500, seed=5, funding_rate=-0.0001)
    rec = run_backtest(spec, neg, S, E, costs=CostModel(0.0, 0.0, "fixed_bps", 0.0, True))
    assert rec.metrics["funding_paid"] < 0  # long receives when funding is negative


def test_deterministic_and_window_independent_of_later_data(data: StrategyData) -> None:
    spec = builtin_spec("BTC-001")
    end = START + timedelta(hours=2000)
    a = run_backtest(spec, data, S, end)
    b = run_backtest(spec, data, S, end)
    assert a.metrics == b.metrics and a.equity.equals(b.equity)
    truncated = StrategyData(
        instrument_id=data.instrument_id,
        timeframe="1h",
        candles=data.candles.filter(pl.col("close_time") <= end),
        context_timeframe="4h",
        context=data.context.filter(pl.col("close_time") <= end)
        if data.context is not None
        else None,
        funding=data.funding,
        regime=data.regime,
        dataset_refs=data.dataset_refs,
    )
    c = run_backtest(spec, truncated, S, end)
    assert c.metrics == a.metrics


def test_end_of_data_close_and_window_bounds(data: StrategyData) -> None:
    r = run_backtest(builtin_spec("BENCH-001"), data, S, E)
    assert len(r.trades) == 1 and r.trades[0].exit_reason == "end_of_data"
    assert r.equity["open_time"][0] >= S and r.equity["close_time"][-1] <= E
    assert r.equity["position"][-1] == 0
    with pytest.raises(BacktestError):
        run_backtest(builtin_spec("BENCH-001"), data, E, E + timedelta(days=5))


def test_regime_gate_blocks_entries() -> None:
    data = synthetic_data(2500, seed=5)
    assert data.regime is not None
    unknown = replace(
        data, regime=data.regime.with_columns(pl.lit(None, pl.String).alias("regime_label"))
    )
    # the strategy's own direction filter off, so entries reach the spec-level regime gate
    off = [
        {
            "name": "require_regime_direction",
            "value": False,
            "rationale": "test",
            "research_ref": None,
        }
    ]
    free = run_backtest(builtin_spec("BTC-001"), data, S, E, overrides=off)
    assert free.trades
    r = run_backtest(builtin_spec("BTC-001"), unknown, S, E, overrides=off)
    assert r.trades == [] and r.diagnostics["blocked_decisions"].get("regime_blocked", 0) > 0


def test_trade_outcomes_signals_and_breakdown_are_valid_contracts(data: StrategyData) -> None:
    spec = builtin_spec("BTC-001")
    r = run_backtest(spec, data, S, E, signal_scope="req_test")
    outs = trade_outcomes(spec, r.trades, "bt_test", data.source_refs())
    assert outs and all(to_payload(o)["mode"] == "backtest" for o in outs)
    assert {o.exit_reason for o in outs} <= {"signal", "stop_loss", "max_holding", "end_of_data"}
    refs = feature_refs_of(load_impl(spec))
    sigs = [signal_from_record(spec, d, feature_refs=refs) for d in r.decisions]
    assert all(s.generated_at == s.bar_close_time for s in sigs)
    assert len({s.idempotency_key for s in sigs}) == len(sigs)
    rb = regime_breakdown(r)
    assert sum(v["bars"] for v in rb.values()) == r.equity.height
    assert sum(v["trades_entered"] for v in rb.values()) == len(r.trades)


def test_latest_signal_uses_only_closed_bars(data: StrategyData) -> None:
    spec = builtin_spec("BTC-004")
    as_of = START + timedelta(hours=2000, minutes=30)  # mid-bar: last closed bar ends 20:00
    sig = latest_signal(spec, data, PositionView(), as_of)
    assert sig.bar_close_time == START + timedelta(hours=2000)
    assert sig.mode == "paper" and sig.action in ("enter_long", "enter_short", "hold")
    again = latest_signal(spec, data, PositionView(), as_of)
    assert again.idempotency_key == sig.idempotency_key and again.signal_id == sig.signal_id

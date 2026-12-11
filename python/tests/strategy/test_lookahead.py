"""No look-ahead: perturbing bars after t never changes features or decisions up to t; actions
execute at the next bar's open at the earliest. All data is SYNTHETIC (generated here)."""

from __future__ import annotations

from datetime import timedelta

import numpy as np
import polars as pl
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from quantlab.market.candles import resample_candles
from quantlab.strategy.backtest import prepare_frame, run_backtest
from quantlab.strategy.data import StrategyData
from quantlab.strategy.spec import builtin_spec, effective_params, load_impl
from tests.strategy.synthetic import START, synthetic_data

BUILTINS = ["BTC-001", "BTC-002", "BTC-003", "BTC-004", "BENCH-001"]
N = 1500


def _perturb(data: StrategyData, cut: int, seed: int) -> StrategyData:
    """Replace every 1h bar with index > cut by different synthetic values (and recompute the
    4h context and regime labels for those bars only)."""
    rng = np.random.default_rng(seed)
    c = data.candles
    n = c.height
    factor = np.ones(n)
    factor[cut + 1 :] = np.exp(np.cumsum(rng.normal(0, 0.02, n - cut - 1)))
    wild = c.with_columns(
        (pl.col(k) * pl.Series(factor)).alias(k) for k in ("open", "high", "low", "close")
    ).with_columns(pl.col("volume") * pl.Series(np.where(np.arange(n) > cut, 3.0, 1.0)))
    assert data.regime is not None
    labels = data.regime["regime_label"].to_list()
    for i in range(cut + 1, n):
        labels[i] = ["bearish_high_vol", "bullish_high_vol", "unknown"][int(rng.integers(3))]
    regime = data.regime.with_columns(pl.Series("regime_label", labels))
    return StrategyData(
        instrument_id=data.instrument_id,
        timeframe="1h",
        candles=wild,
        context_timeframe="4h",
        context=resample_candles(wild, "1h", "4h"),
        funding=data.funding,
        regime=regime,
        dataset_refs=data.dataset_refs,
    )


@pytest.fixture(scope="module")
def base_data() -> StrategyData:
    return synthetic_data(N, seed=11)


@pytest.mark.parametrize("sid", BUILTINS)
@settings(
    max_examples=6, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(cut=st.integers(300, N - 50), seed=st.integers(0, 10_000))
def test_features_and_decisions_unchanged_by_future_bars(
    base_data: StrategyData, sid: str, cut: int, seed: int
) -> None:
    spec = builtin_spec(sid)
    impl = load_impl(spec)
    params = effective_params(spec)
    other = _perturb(base_data, cut, seed)
    f1 = prepare_frame(spec, base_data, params, impl).head(cut + 1)
    f2 = prepare_frame(spec, other, params, impl).head(cut + 1)
    assert f1.equals(f2), "features up to t changed when only bars after t changed"
    cut_time = base_data.candles["close_time"][cut]
    start = START + timedelta(days=15)
    r1 = run_backtest(spec, base_data, start, START + timedelta(hours=N), engine="vectorized")
    r2 = run_backtest(spec, other, start, START + timedelta(hours=N), engine="vectorized")
    d1 = [(d.bar_close_time, d.decision) for d in r1.decisions if d.bar_close_time <= cut_time]
    d2 = [(d.bar_close_time, d.decision) for d in r2.decisions if d.bar_close_time <= cut_time]
    assert d1 == d2
    e1 = r1.equity.filter(pl.col("close_time") <= cut_time)
    e2 = r2.equity.filter(pl.col("close_time") <= cut_time)
    assert e1.equals(e2)


def test_context_uses_last_closed_4h_bar_only(base_data: StrategyData) -> None:
    f = base_data.base
    # every 1h row sees a 4h bar that closed at or before the 1h bar's close
    ok = f.filter(pl.col("ctx_close_time").is_not_null())
    assert (ok["ctx_close_time"] <= ok["close_time"]).all()
    # 1h bar closing at 03:00 sees the 4h bar that closed at 00:00, not the one closing 04:00
    row = f.filter(pl.col("close_time") == START + timedelta(days=3, hours=3))
    assert row["ctx_close_time"][0] == START + timedelta(days=3)
    row = f.filter(pl.col("close_time") == START + timedelta(days=3, hours=4))
    assert row["ctx_close_time"][0] == START + timedelta(days=3, hours=4)


@pytest.mark.parametrize("engine", ["vectorized", "event_driven"])
@pytest.mark.parametrize("sid", BUILTINS)
def test_next_bar_execution(base_data: StrategyData, sid: str, engine: str) -> None:
    spec = builtin_spec(sid)
    r = run_backtest(
        spec, base_data, START + timedelta(days=15), START + timedelta(hours=N), engine=engine
    )  # type: ignore[arg-type]
    by_signal = {d.signal_id: d for d in r.decisions}
    assert r.trades, "synthetic data should produce trades"
    for t in r.trades:
        entry_sig = by_signal[t.signal_ids[0]]
        assert entry_sig.decision.is_entry
        # entry fills exactly at the open of the bar after the signal bar
        assert t.entry_time == entry_sig.bar_close_time
        assert t.entry_time > entry_sig.bar_open_time
        assert t.meta["regime_label"] == entry_sig.regime_label
    eq = r.equity
    closes = dict(zip(eq["open_time"].to_list(), eq["close"].to_list(), strict=True))
    for t in r.trades:
        if t.exit_reason in ("signal", "max_holding"):
            assert t.exit_time in closes  # exit at a bar open (market order next bar)

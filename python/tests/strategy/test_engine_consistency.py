"""Vectorized vs event-driven agreement on the same strategy and SYNTHETIC data.

Documented tolerance: with exchange lot/tick rounding (BTCUSDT perp spec) the engines agree to
within 0.5 % of initial capital in net return and identical trade counts on these data; with
rounding removed (fine instrument) they agree to ~1e-9 - every remaining difference is the
rounding / exchange-minimum handling of the event-driven engine."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from quantlab.sim import CostModel, InstrumentSpec
from quantlab.strategy.backtest import run_backtest
from quantlab.strategy.data import StrategyData
from quantlab.strategy.spec import builtin_spec
from tests.strategy.synthetic import START, synthetic_data

BUILTINS = ["BTC-001", "BTC-002", "BTC-003", "BTC-004", "BENCH-001"]
FINE = InstrumentSpec(
    "binance:usdm_perp:BTCUSDT",
    Decimal("1e-10"),
    Decimal("1e-12"),
    Decimal("1e-12"),
    Decimal(0),
    True,
    True,
)


@pytest.fixture(scope="module")
def data() -> StrategyData:
    return synthetic_data(3000, seed=3)


def _pair(
    spec_id: str, data: StrategyData, **kw: object
) -> tuple[dict[str, float], dict[str, float], int, int]:
    spec = builtin_spec(spec_id)
    args = (spec, data, START + timedelta(days=30), START + timedelta(hours=3000))
    v = run_backtest(*args, engine="vectorized", **kw)  # type: ignore[arg-type]
    e = run_backtest(*args, engine="event_driven", **kw)  # type: ignore[arg-type]
    return v.metrics, e.metrics, len(v.trades), len(e.trades)


@pytest.mark.parametrize("sid", BUILTINS)
def test_agree_with_exchange_rounding(data: StrategyData, sid: str) -> None:
    vm, em, vt, et = _pair(sid, data)
    assert vt == et
    assert abs(vm["net_return"] - em["net_return"]) < 0.005
    assert abs(vm["fees_paid"] - em["fees_paid"]) / max(1.0, vm["fees_paid"]) < 0.01
    assert vm["exposure"] == pytest.approx(em["exposure"], abs=1e-9)


@pytest.mark.parametrize("model", ["fixed_bps", "volatility_scaled", "spread_plus_impact"])
@pytest.mark.parametrize("sid", BUILTINS)
def test_agree_exactly_without_rounding(data: StrategyData, sid: str, model: str) -> None:
    costs = CostModel(5.0, 2.0, model, 3.0, True)  # type: ignore[arg-type]
    vm, em, vt, et = _pair(sid, data, costs=costs, instrument=FINE)
    assert vt == et
    for k in (
        "net_return",
        "gross_return",
        "fees_paid",
        "slippage_paid",
        "funding_paid",
        "sharpe",
        "max_drawdown",
    ):
        assert vm[k] == pytest.approx(em[k], rel=1e-7, abs=1e-7), k

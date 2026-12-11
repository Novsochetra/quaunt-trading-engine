"""Conservative OHLC fill rules (pure functions and through the simulator)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from quantlab.sim import (
    CostModel,
    Order,
    Simulator,
    limit_reference,
    stop_and_target_resolution,
    stop_reference,
)
from tests.sim.helpers import FINE, NO_COSTS, T0, bar, market

D = Decimal


def test_stop_reference_gap_touch_and_untouched() -> None:
    b = bar(0, 95, 99, 90, 92)
    assert stop_reference("sell", D("97"), b) == D("95")  # gapped below the stop: open
    assert stop_reference("sell", D("91"), b) == D("91")  # touched intrabar: stop price
    assert stop_reference("sell", D("89"), b) is None
    assert stop_reference("buy", D("94"), b) == D("95")  # buy stop gapped through
    assert stop_reference("buy", D("98"), b) == D("98")
    assert stop_reference("buy", D("100"), b) is None


def test_limit_requires_trade_through() -> None:
    b = bar(0, 100, 105, 95, 101)
    assert limit_reference("buy", D("95"), b, is_new=False) is None  # touched only
    assert limit_reference("buy", D("96"), b, is_new=False) == (D("96"), "maker")
    assert limit_reference("sell", D("105"), b, is_new=False) is None
    assert limit_reference("sell", D("104"), b, is_new=False) == (D("104"), "maker")
    # new marketable limit fills at the open as taker
    assert limit_reference("buy", D("102"), b, is_new=True) == (D("100"), "taker")
    # resting limit gapped through: no price improvement
    assert limit_reference("buy", D("102"), b, is_new=False) == (D("102"), "maker")


def test_worst_case_resolution() -> None:
    assert stop_and_target_resolution(D("1"), D("2")) == "stop"
    assert stop_and_target_resolution(None, D("2")) == "target"
    assert stop_and_target_resolution(None, None) == "none"


def test_market_order_fills_at_next_bar_open_with_slippage() -> None:
    cm = CostModel(0.0, 0.0, "fixed_bps", 10.0, False)
    sim = Simulator(FINE, cm, D("100000"))
    sim.process_bar(bar(0, 100, 101, 99, 100))
    sim.submit(market("o1", "buy", "1"))
    fills = sim.process_bar(bar(1, 102, 103, 101, 102))
    assert len(fills) == 1
    f = fills[0]
    assert f.time == T0 + (bar(1, 1, 1, 1, 1).open_time - T0)
    assert f.reference_price == D("102") and f.price == D("102.1020")
    assert f.slippage_cost == D("0.1020")


def test_both_stop_and_take_profit_in_one_bar_stop_wins() -> None:
    sim = Simulator(FINE, NO_COSTS, D("100000"))
    sim.process_bar(bar(0, 100, 100, 100, 100))
    sim.submit(market("o1", "buy", "1", stop="5", tp="5"))
    sim.process_bar(bar(1, 100, 100.5, 99.5, 100))  # entry at 100, stop 95, tp 105
    fills = sim.process_bar(bar(2, 100, 106, 94, 100))  # both touched
    assert [f.purpose for f in fills] == ["stop_loss"]
    assert fills[0].price == D("95")
    assert sim.position == 0 and not sim.orders
    assert sim.portfolio.trades[-1].exit_reason == "stop_loss"


def test_gap_through_stop_fills_at_open() -> None:
    sim = Simulator(FINE, NO_COSTS, D("100000"))
    sim.process_bar(bar(0, 100, 100, 100, 100))
    sim.submit(market("o1", "buy", "1", stop="5"))
    sim.process_bar(bar(1, 100, 101, 99, 100))
    fills = sim.process_bar(bar(2, 90, 92, 88, 91))  # opens below the 95 stop
    assert fills[0].price == D("90") and fills[0].reference_price == D("90")
    assert sim.portfolio.trades[-1].net_pnl == D("-10")


def test_take_profit_not_touched_stays_working_then_fills_on_trade_through() -> None:
    sim = Simulator(FINE, NO_COSTS, D("100000"))
    sim.process_bar(bar(0, 100, 100, 100, 100))
    sim.submit(market("o1", "buy", "1", tp="5"))
    sim.process_bar(bar(1, 100, 105, 99, 104))  # high == tp: touch only, no fill
    assert sim.position == 1
    fills = sim.process_bar(bar(2, 104, 105.5, 103, 105))
    assert fills[0].purpose == "take_profit" and fills[0].price == D("105")
    assert fills[0].liquidity == "maker" and fills[0].slippage_cost == 0


def test_stop_in_entry_bar_is_live() -> None:
    sim = Simulator(FINE, NO_COSTS, D("100000"))
    sim.process_bar(bar(0, 100, 100, 100, 100))
    sim.submit(market("o1", "sell", "1", stop="2"))
    fills = sim.process_bar(bar(1, 100, 103, 99, 101))  # short at 100, stop 102 hit same bar
    assert [f.purpose for f in fills] == ["entry", "stop_loss"]
    assert sim.position == 0
    assert sim.portfolio.trades[0].net_pnl == D("-2")


def test_limit_order_not_touched_does_not_fill() -> None:
    sim = Simulator(FINE, NO_COSTS, D("100000"))
    sim.process_bar(bar(0, 100, 100, 100, 100))
    sim.submit(Order("l1", "buy", D("1"), "limit", "entry", T0, limit_price=D("95")))
    assert sim.process_bar(bar(1, 100, 101, 95, 100)) == []  # low == limit: no fill
    fills = sim.process_bar(bar(2, 100, 101, 94.9, 100))
    assert fills[0].price == D("95") and fills[0].liquidity == "maker"


@pytest.mark.parametrize("bad", [(100, 99, 98, 100), (100, 101, 100.5, 100)])
def test_inconsistent_bar_rejected(bad: tuple[float, float, float, float]) -> None:
    with pytest.raises(ValueError):
        bar(0, *bad)

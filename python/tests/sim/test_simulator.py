"""Accounting identities, funding timing, rounding and order handling in the simulator."""

from __future__ import annotations

from decimal import Decimal

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from quantlab.sim import (
    BTCUSDT_PERP,
    BTCUSDT_SPOT,
    CostModel,
    FundingEvent,
    FundingSchedule,
    SimulationError,
    Simulator,
    metrics_from_simulator,
)
from tests.sim.helpers import FINE, NO_COSTS, T0, H, bar, market

D = Decimal
COSTS = CostModel(5.0, 2.0, "fixed_bps", 3.0, True)


def _check_identities(sim: Simulator) -> None:
    p = sim.portfolio
    for pt in sim.equity_curve:
        assert pt.equity == pt.cash + pt.position * pt.close
    for t in p.trades:
        assert t.gross_pnl == t.net_pnl + t.fees + t.slippage + t.funding


def test_round_trip_accounting_with_costs_and_funding() -> None:
    sim = Simulator(FINE, COSTS, D("100000"))
    sched = FundingSchedule(
        [FundingEvent(T0 + 2 * H, D("0.0001")), FundingEvent(T0 + 5 * H, D("0.0002"))]
    )
    sim.process_bar(bar(0, 100, 100, 100, 100), funding=sched.due(T0))
    sim.submit(market("o1", "buy", "10"))
    for i, px in enumerate([100, 101, 102, 103], start=1):
        sim.process_bar(bar(i, px, px + 0.5, px - 0.5, px), funding=sched.due(T0 + i * H))
    sim.submit(market("o2", "sell", "10", purpose="exit", reduce_only=True))
    sim.process_bar(bar(5, 104, 104.5, 103.5, 104), funding=sched.due(T0 + 5 * H))
    _check_identities(sim)
    t = sim.portfolio.trades[0]
    # entry 100 * (1 + 3bp) = 100.03, exit 104 * (1 - 3bp) = 103.9688
    assert t.entry_price == D("100.03") and t.exit_price == D("103.9688")
    fees = D("10") * (D("100.03") + D("103.9688")) * D("5") / D("10000")
    assert t.fees == fees
    # funding is charged on the position held across each funding instant, at the open of the
    # bar starting then, BEFORE that bar's fills: 02:00 (open 101) and 05:00 (open 104 - the
    # exit fills at that open, after funding)
    assert t.funding == D("10") * D("101") * D("0.0001") + D("10") * D("104") * D("0.0002")
    assert t.slippage == D("10") * (D("0.03") + D("0.0312"))
    assert t.gross_pnl == D("40")  # 10 * (104 - 100) at reference prices
    # equity change == sum of trade net PnL once flat
    assert sim.equity() - D("100000") == t.net_pnl
    assert t.holding_bars == 4 and t.exit_reason == "signal"


def test_funding_short_receives_and_not_charged_when_flat_or_entering_at_funding_open() -> None:
    sim = Simulator(FINE, NO_COSTS, D("100000"))
    sim.process_bar(bar(0, 100, 100, 100, 100), funding=[FundingEvent(T0, D("0.01"))])
    assert sim.portfolio.funding_paid == 0  # flat
    sim.submit(market("o1", "sell", "1"))
    # entry at the open of the funding bar: funding is charged before the fill -> not paid
    sim.process_bar(bar(1, 100, 100, 100, 100), funding=[FundingEvent(T0 + H, D("0.01"))])
    assert sim.portfolio.funding_paid == 0
    sim.process_bar(bar(2, 100, 100, 100, 100), funding=[FundingEvent(T0 + 2 * H, D("0.01"))])
    assert sim.portfolio.funding_paid == D("-1")  # short receives 1 * 100 * 1%
    assert sim.equity() == D("100001")


def test_funding_schedule_consumes_each_event_once() -> None:
    s = FundingSchedule([FundingEvent(T0 + 8 * H, D("1")), FundingEvent(T0, D("2"))])
    s.skip_until(T0 + H)
    assert s.due(T0 + 7 * H) == []
    assert [e.rate for e in s.due(T0 + 9 * H)] == [D("1")]
    assert s.due(T0 + 20 * H) == []


def test_spot_funding_never_applies_and_short_refused() -> None:
    sim = Simulator(BTCUSDT_SPOT, COSTS, D("100000"))
    with pytest.raises(SimulationError):
        sim.submit(market("o1", "sell", "1"))
    sim.process_bar(bar(0, 100, 100, 100, 100))
    sim.submit(market("o2", "buy", "1"))
    sim.process_bar(bar(1, 100, 100, 100, 100), funding=[FundingEvent(T0 + H, D("0.5"))])
    assert sim.portfolio.funding_paid == 0


def test_lot_rounding_and_exchange_minimums() -> None:
    sim = Simulator(BTCUSDT_PERP, NO_COSTS, D("100000"))
    sim.process_bar(bar(0, 50000, 50000, 50000, 50000))
    sim.submit(market("o1", "buy", "0.12345"))
    sim.process_bar(bar(1, 50000, 50000, 50000, 50000))
    assert sim.position == D("0.123")  # floored to the 0.001 lot
    sim2 = Simulator(BTCUSDT_PERP, NO_COSTS, D("100000"))
    sim2.process_bar(bar(0, 50000, 50000, 50000, 50000))
    sim2.submit(market("o1", "buy", "0.001"))  # 50 USDT < 100 USDT min notional
    assert sim2.process_bar(bar(1, 50000, 50000, 50000, 50000)) == []
    assert sim2.stats.rejected_orders


def test_reversal_splits_into_two_trades_and_reduce_only_is_capped() -> None:
    sim = Simulator(FINE, NO_COSTS, D("100000"))
    sim.process_bar(bar(0, 100, 100, 100, 100))
    sim.submit(market("o1", "buy", "2"))
    sim.process_bar(bar(1, 100, 100, 100, 100))
    sim.submit(market("o2", "sell", "3"))
    sim.process_bar(bar(2, 110, 110, 110, 110))
    assert sim.position == D("-1")
    assert len(sim.portfolio.trades) == 1 and sim.portfolio.trades[0].net_pnl == D("20")
    sim.submit(market("o3", "buy", "5", purpose="exit", reduce_only=True))
    sim.process_bar(bar(3, 100, 100, 100, 100))
    assert sim.position == 0 and sim.portfolio.trades[1].net_pnl == D("10")
    _check_identities(sim)


def test_overlapping_bar_rejected_and_liquidation_at_close() -> None:
    sim = Simulator(FINE, COSTS, D("1000"))
    sim.process_bar(bar(0, 100, 100, 100, 100))
    with pytest.raises(SimulationError):
        sim.process_bar(bar(0, 100, 100, 100, 100))
    sim.submit(market("o1", "buy", "1"))
    sim.process_bar(bar(1, 100, 101, 99, 100))
    fill = sim.liquidate_at_close()
    assert fill is not None and fill.reference_price == D("100")
    assert sim.portfolio.trades[-1].exit_reason == "end_of_data"
    assert sim.equity_curve[-1].position == 0
    _check_identities(sim)


@settings(max_examples=40, deadline=None)
@given(
    st.lists(st.tuples(st.integers(-3, 3), st.floats(-0.03, 0.03)), min_size=5, max_size=40),
    st.floats(-0.001, 0.001),
)
def test_property_identities_random_order_flow(steps: list[tuple[int, float]], rate: float) -> None:
    """SYNTHETIC random order flow: equity = cash + position*mark; when flat, equity change =
    sum of trade net PnL; gross = net + fees + slippage + funding per trade."""
    sim = Simulator(FINE, COSTS, D("1000000"))
    px = 100.0
    for i, (q, r) in enumerate(steps):
        o = round(px, 2)
        px = max(1.0, px * (1 + r))
        c = round(px, 2)
        sim.process_bar(
            bar(i, o, max(o, c) + 0.5, min(o, c) - 0.5, c),
            funding=[FundingEvent(T0 + i * H, D(repr(rate)))] if i % 8 == 0 else [],
        )
        if q:
            sim.submit(market(f"o{i}", "buy" if q > 0 else "sell", str(abs(q))))
    sim.liquidate_at_close()
    _check_identities(sim)
    p = sim.portfolio
    assert sim.position == 0
    total = sum((t.net_pnl for t in p.trades), D(0))
    # exact up to Decimal's 28-digit context (fees of a reversal fill are split pro rata)
    assert abs(sim.equity() - D("1000000") - total) < D("1e-12")
    m = metrics_from_simulator(sim)
    assert m["bars"] == len(steps) and m["trade_count"] == len(p.trades)
    assert np.isclose(m["net_return"], float(total) / 1e6)


@pytest.mark.parametrize(
    ("steps", "rate"),
    [
        # a 3-lot buy reversing a 1-lot short: the closing third of the fee is not exact
        ([(0, 0.0), (0, 0.0), (-1, 0.0), (3, 0.0), (0, 0.0)], 0.0),
        # a funding rate far below any real one: the payment needs more than 28 digits
        ([(0, 0.0)] * 6 + [(1, 0.0), (0, 0.0), (0, 0.0)], 1.175494351e-38),
    ],
)
def test_identities_exact_for_split_fees_and_tiny_funding(
    steps: list[tuple[int, float]], rate: float
) -> None:
    """Regression (hypothesis finds): per-trade gross == net + fees + slippage + funding exactly."""
    test_property_identities_random_order_flow.hypothesis.inner_test(steps, rate)  # type: ignore[attr-defined]

"""Paper replay vs the Engine 05 event-driven backtest on the same SYNTHETIC data.

Both use the same decision step (``gated_decision``), the same fill/cost model
(``quantlab.sim.Simulator.process_bar``: next-bar-open market fills, worst-case protective
stops, funding at the real funding timestamps) and the same sizing rule, so the closed trades
must be identical. Documented tolerance: **exact** equality of entry/exit times, direction,
quantity, entry/exit prices (Decimal) and of fees, slippage, funding and net PnL (floats in the
``TradeOutcome`` contract: equal to 1e-12 relative) for every trade closed by the strategy, its
stop or max-holding. The one expected difference is the end of the window: the backtest
liquidates the open position at the last bar (``end_of_data``) while a paper session keeps it.
Latency (500 ms) does not change fills: an order decided at bar close + latency still executes
at the next bar's open, as in the backtest.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from quantlab.execution import journal
from quantlab.strategy.backtest import run_backtest
from tests.execution.conftest import ReferenceRun

pytestmark = pytest.mark.integration


def test_paper_replay_matches_event_driven_backtest(reference_run: ReferenceRun) -> None:
    w, summary = reference_run.world, reference_run.summary
    bt = run_backtest(
        w.spec,
        w.data,
        reference_run.start,
        reference_run.end,
        engine="event_driven",
        initial_capital=100_000.0,
    )
    with w.conn() as conn:
        outcomes = journal.session_outcomes(conn, summary.session.session_id)
        snap = journal.latest_position(conn, summary.session.session_id)
    closed_bt = [t for t in bt.trades if t.exit_reason != "end_of_data"]
    assert len(closed_bt) >= 5, "synthetic data should produce several round trips"
    assert summary.session.status == "completed", summary.session.halt_reason
    assert [(o.entry_time, o.exit_time, o.direction) for o in outcomes] == [
        (t.entry_time, t.exit_time, t.direction) for t in closed_bt
    ]
    for o, t in zip(outcomes, closed_bt, strict=True):
        assert Decimal(o.quantity) == t.quantity
        assert Decimal(o.entry_price) == t.entry_price
        assert Decimal(o.exit_price) == t.exit_price
        assert o.exit_reason == t.exit_reason
        assert o.fees_quote == pytest.approx(float(t.fees), rel=1e-12)
        assert o.slippage_quote == pytest.approx(float(t.slippage), rel=1e-12)
        assert o.funding_quote == pytest.approx(float(t.funding), rel=1e-12, abs=1e-9)
        assert o.net_pnl_quote == pytest.approx(float(t.net_pnl), rel=1e-12, abs=1e-9)
    # the documented difference: the backtest liquidates at the end, the paper session does not
    open_bt = [t for t in bt.trades if t.exit_reason == "end_of_data"]
    assert snap is not None and snap.reconciled
    expected_qty = Decimal(0)
    if open_bt:
        expected_qty = open_bt[0].quantity * (1 if open_bt[0].direction == "long" else -1)
    assert Decimal(snap.quantity) == expected_qty

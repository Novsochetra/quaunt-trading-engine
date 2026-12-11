"""Pure unit tests (no DB): sizing, permission checks, client order ids, reconciliation,
order state machine, point-in-time signal routing. Inputs are SYNTHETIC."""

from __future__ import annotations

import dataclasses
import re
from datetime import timedelta
from decimal import Decimal

import polars as pl
import pytest

from quantlab.execution.accounting import AccountState, reconcile
from quantlab.execution.journal import ALLOWED_TRANSITIONS
from quantlab.execution.orders import client_order_id
from quantlab.execution.permissions import PermissionGrant, check_grant
from quantlab.execution.router import MarketView, check_freshness, route_signal
from quantlab.execution.sizing import size_entry, stop_loss_price
from quantlab.execution.venue import TERMINAL_STATUSES, VenueAccount
from quantlab.sim import BTCUSDT_PERP, CostModel, Portfolio
from quantlab.strategy.base import PositionView
from quantlab.strategy.data import StrategyData
from tests.risk.factories import BTC, NOW, make_approval, make_permission, make_policy
from tests.strategy.conftest import make_spec
from tests.strategy.synthetic import synthetic_data

STRAT = {"strategy_id": "synthetic_trend", "strategy_version": "1.0.0"}


# ------------------------------------------------------------------ sizing
def test_sizing_matches_backtest_rule_and_rounds_down() -> None:
    policy = make_policy(
        max_position_notional_quote="1000000",
        max_order_notional_quote="1000000",
        max_portfolio_exposure_quote="1000000",
        max_leverage="10",
    )
    perm = make_permission(max_position_notional_quote=1e9, max_leverage=10)
    r = size_entry(0.5, Decimal(100_000), Decimal("43210.7"), BTCUSDT_PERP, policy, perm, BTC)
    raw = Decimal("0.5") * Decimal(100_000) / Decimal("43210.7")
    assert r.skipped_reason is None and r.capped_by == ()
    assert r.quantity == BTCUSDT_PERP.round_qty(raw) == Decimal("1.157")
    assert isinstance(r.quantity, Decimal) and r.quantity <= raw


def test_sizing_caps_and_minimums() -> None:
    policy = make_policy()  # max_position_notional 10000, max_order_notional 5000
    perm = make_permission(max_position_notional_quote=8000)
    r = size_entry(1.0, Decimal(100_000), Decimal(50_000), BTCUSDT_PERP, policy, perm, BTC)
    assert r.quantity == Decimal("0.1")  # 5000 / 50000
    assert "policy.max_order_notional_quote" in r.capped_by
    assert r.notional_quote <= Decimal(5000)
    tiny = size_entry(0.0001, Decimal(1000), Decimal(50_000), BTCUSDT_PERP, policy, perm, BTC)
    assert tiny.skipped_reason is not None  # never rounded UP to the minimum
    other = size_entry(0.5, Decimal(1000), Decimal(50_000), BTCUSDT_PERP, policy, perm, "x:y:z")
    assert other.skipped_reason and "not in risk policy" in other.skipped_reason


def test_stop_loss_price_is_tick_rounded_and_sided() -> None:
    assert stop_loss_price("buy", Decimal("50000"), Decimal("123.456"), BTCUSDT_PERP) == Decimal(
        "49876.5"
    )
    assert stop_loss_price("sell", Decimal("50000"), Decimal("100"), BTCUSDT_PERP) == Decimal(
        "50100.0"
    )
    assert stop_loss_price("buy", Decimal("50000"), None, BTCUSDT_PERP) is None


# ------------------------------------------------------------------ permissions
def _grant(**perm: object) -> PermissionGrant:
    return PermissionGrant(make_permission(**perm), make_approval())


def _check(grant: PermissionGrant | None, mode: str = "paper", version: str = "1.0.0") -> list[str]:
    c = check_grant(
        grant, strategy_id="synthetic_trend", strategy_version=version, mode=mode, now=NOW
    )
    assert c.ok == (not c.reasons)
    return list(c.reasons)


def test_permission_checks_fail_closed() -> None:
    assert _check(_grant()) == []
    assert _check(None)
    assert any("another strategy version" in r for r in _check(_grant(), version="1.0.1"))
    assert any("mode paper != live" in r for r in _check(_grant(), mode="live"))
    revoked = _grant(revoked=True, revoked_at="2026-12-11T00:00:00Z", revoked_reason="x")
    assert any("revoked" in r for r in _check(revoked))
    assert any("expired" in r for r in _check(_grant(expires_at="2026-12-11T11:00:00Z")))
    assert any("not yet valid" in r for r in _check(_grant(granted_at="2026-12-12T00:00:00Z")))
    no_approval = PermissionGrant(make_permission(), None)
    assert any("approval record missing" in r for r in _check(no_approval))


def test_paper_permission_or_system_approval_never_allows_live() -> None:
    live_perm = make_permission(mode="live")
    paper_stage = PermissionGrant(live_perm, make_approval())  # approved to paper_trading only
    assert any("does not allow live" in r for r in _check(paper_stage, mode="live"))
    human_live = PermissionGrant(
        live_perm, make_approval(stage_from="human_approval", stage_to="controlled_live_eligible")
    )
    assert _check(human_live, mode="live") == []
    assert _check(human_live, mode="paper")  # and a live permission is not a paper one


# ------------------------------------------------------------------ order ids / state machine
def test_client_order_id_is_deterministic_and_venue_safe() -> None:
    a = client_order_id("xs_1", "sig_key", "entry")
    assert a == client_order_id("xs_1", "sig_key", "entry")
    assert a != client_order_id("xs_1", "sig_key", "exit")
    assert a != client_order_id("xs_2", "sig_key", "entry")
    assert re.fullmatch(r"[.A-Z:/a-z0-9_-]{1,36}", a)  # Binance newClientOrderId alphabet


def test_order_state_machine() -> None:
    assert ALLOWED_TRANSITIONS["new"] >= {"submitted", "rejected"}
    assert "filled" in ALLOWED_TRANSITIONS["partially_filled"]
    assert "submitted" not in ALLOWED_TRANSITIONS["partially_filled"]
    for t in TERMINAL_STATUSES:
        assert ALLOWED_TRANSITIONS[t] == frozenset()
    assert "new" not in ALLOWED_TRANSITIONS["submitted"]


# ------------------------------------------------------------------ reconciliation
def test_reconcile_detects_position_cash_and_order_mismatches() -> None:
    costs = CostModel(5.0, 2.0, "fixed_bps", 2.0, True)
    p = Portfolio(Decimal(1000), costs)
    state = AccountState(p, [])
    ok = reconcile(state, VenueAccount({BTC: Decimal(0)}, Decimal(1000), frozenset()), BTC, set())
    assert ok.reconciled and ok.diff is None
    bad = reconcile(
        state, VenueAccount({BTC: Decimal("0.5")}, Decimal(999), frozenset({"c1"})), BTC, {"c2"}
    )
    assert not bad.reconciled
    assert bad.diff is not None
    for frag in ("position internal 0 != venue 0.5", "cash", "c1", "c2"):
        assert frag in bad.diff


# ------------------------------------------------------------------ router: no look-ahead
def _truncate(d: StrategyData, n: int) -> StrategyData:
    cut = d.candles["close_time"][n - 1]
    return dataclasses.replace(
        d,
        candles=d.candles.head(n),
        context=None if d.context is None else d.context.filter(pl.col("close_time") <= cut),
        funding=None if d.funding is None else d.funding.filter(pl.col("funding_time") <= cut),
        regime=None if d.regime is None else d.regime.filter(pl.col("close_time") <= cut),
    )


@pytest.mark.parametrize("n", [700, 900, 1100])
def test_point_in_time_signal_equals_full_history_signal(n: int) -> None:
    """The decision on bar i is identical whether later bars exist or not (no look-ahead), so
    a replay over full history reproduces what a live router would have done."""
    spec = make_spec(strategy_id="XT-900")
    full = synthetic_data(1500, seed=11)
    mv_full = MarketView.build(spec, full)
    mv_pit = MarketView.build(spec, _truncate(full, n))
    i = n - 1
    assert mv_pit.close_time(i) == mv_full.close_time(i)
    flat = PositionView()
    now = mv_full.close_time(i) + timedelta(milliseconds=500)
    a = route_signal(mv_full, i, flat, mode="paper", scope="s", generated_at=now)
    b = route_signal(mv_pit, i, flat, mode="paper", scope="s", generated_at=now)
    assert a.decision == b.decision and a.regime_label == b.regime_label
    assert mv_full.features(i) == mv_pit.features(i)


def test_freshness_requires_the_latest_closed_bar() -> None:
    spec = make_spec(strategy_id="XT-901")
    mv = MarketView.build(spec, synthetic_data(400, seed=3))
    i = 300
    close = mv.close_time(i)
    assert check_freshness(mv, i, close + timedelta(seconds=1), 30).ok
    stale = check_freshness(mv, i, close + timedelta(seconds=45), 30)
    assert not stale.ok
    later_bar = check_freshness(mv, i, close + timedelta(hours=1, seconds=1), 30)
    assert not later_bar.ok  # a newer bar has closed: deciding on bar i would be stale

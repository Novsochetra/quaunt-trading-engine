"""Unit tests per pre-trade check: pass, fail, boundary equality, missing input (fail closed).

All inputs are SYNTHETIC (see factories)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest

from quantlab.contracts import to_payload
from quantlab.risk import CHECK_NAMES, MarketQuote, evaluate
from quantlab.risk import guard as guard_mod
from tests.risk.factories import (
    BTC,
    MARK,
    NOW,
    check,
    failed,
    key,
    make_approval,
    make_context,
    make_order,
    make_permission,
    make_policy,
    make_position,
    make_request,
    quotes,
    run,
    settings,
)


def only_fails(name: str, **kw: Any) -> None:
    a = run(**kw)
    assert a.decision == "reject"
    assert failed(a) == {name}, failed(a)


def test_baseline_approves_with_every_check_recorded() -> None:
    a = run()
    assert a.decision == "approve"
    assert [c.check for c in a.checks] == list(CHECK_NAMES)
    assert all(c.passed for c in a.checks)
    to_payload(a)  # valid against the canonical schema
    assert a.evaluator == "deterministic"


def test_evaluation_is_deterministic() -> None:
    assert to_payload(run()) == to_payload(run())


def test_unexpected_exception_rejects(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_: Any) -> Any:
        raise RuntimeError("bug")

    monkeypatch.setattr(guard_mod, "_run_checks", boom)
    a = run()
    assert a.decision == "reject"
    assert [c.check for c in a.checks] == ["evaluation_error"]


def test_check_level_exception_fails_only_that_check() -> None:
    ctx = make_context(market={BTC: "not a quote"})
    a = run(context=ctx)
    assert a.decision == "reject"
    assert "market_data_freshness" in failed(a)


# ------------------------------------------------------------------ mode / instrument


def test_mode_not_allowed() -> None:
    only_fails("mode_allowed", policy=make_policy(allowed_modes=["live"]))


def test_instrument_not_in_policy() -> None:
    other = {
        key("ETHUSDT"): {
            "tick_size": "0.01",
            "lot_size": "0.01",
            "min_qty": "0.01",
            "max_qty": "100",
        }
    }
    a = run(policy=make_policy(instruments=other))
    assert "instrument_allowed" in failed(a)
    assert {"order_quantity_bounds", "order_lot_size", "order_tick_size"} <= failed(a)


def test_quote_asset_mismatch() -> None:
    only_fails("instrument_allowed", policy=make_policy(quote_asset="USDC"))


# ------------------------------------------------------------------ kill switch / connection


@pytest.mark.parametrize(("state", "ok"), [(False, True), (True, False), (None, False)])
def test_kill_switch(state: bool | None, ok: bool) -> None:
    a = run(context=make_context(kill_switch_engaged=state))
    assert check(a, "kill_switch").passed is ok
    assert (a.decision == "approve") is ok


def test_kill_switch_allows_exposure_reducing_order() -> None:
    ctx = make_context(kill_switch_engaged=True, positions=(make_position("0.1"),))
    req = make_request(
        side="sell", reduce_only=True, quantity="0.05", order_type="market", limit_price=None
    )
    a = run(req, ctx)
    assert a.decision == "approve", failed(a)
    assert "exposure-reducing" in check(a, "kill_switch").message


def test_kill_switch_blocks_non_reduce_only_closing_order() -> None:
    ctx = make_context(
        kill_switch_engaged=True,
        positions=(make_position("0.1"),),
        stop_loss_price=Decimal("51000"),
    )
    req = make_request(side="sell", quantity="0.05", order_type="market", limit_price=None)
    only_fails("kill_switch", request=req, context=ctx)


@pytest.mark.parametrize("state", [False, None])
def test_exchange_connection_unhealthy(state: bool | None) -> None:
    only_fails("exchange_connection", context=make_context(exchange_connected=state))


# ------------------------------------------------------------------ freshness


def _mark_age(seconds: float) -> dict[str, MarketQuote]:
    return {BTC: MarketQuote(MARK, NOW - timedelta(seconds=seconds))}


def test_market_data_age_boundary() -> None:
    assert run(context=make_context(market=_mark_age(30))).decision == "approve"
    only_fails("market_data_freshness", context=make_context(market=_mark_age(30.001)))


def test_market_data_future_timestamp_fails() -> None:
    only_fails("market_data_freshness", context=make_context(market=_mark_age(-1)))


def test_market_data_missing_fails_closed() -> None:
    a = run(context=make_context(market={}))
    assert a.decision == "reject"
    assert {"market_data_freshness", "max_position_notional", "max_leverage"} <= failed(a)


def test_stale_mark_of_other_held_instrument_fails() -> None:
    ctx = make_context(
        positions=(make_position("1", "ETHUSDT"),),
        market={
            **quotes(),
            key("ETHUSDT"): MarketQuote(Decimal("3000"), NOW - timedelta(minutes=5)),
        },
    )
    only_fails("market_data_freshness", context=ctx)


def test_position_snapshot_age_boundary() -> None:
    ok = make_context(positions=(make_position("0.01", age_s=30),))
    assert run(context=ok).decision == "approve"
    stale = make_context(positions=(make_position("0.01", age_s=31),))
    only_fails("position_data_freshness", context=stale)


def test_unreconciled_position_fails() -> None:
    only_fails(
        "position_data_freshness",
        context=make_context(positions=(make_position("0.01", reconciled=False),)),
    )


def test_position_of_other_mode_fails_closed() -> None:
    a = run(context=make_context(positions=(make_position("0.01", mode="live"),)))
    assert a.decision == "reject"
    assert "position_data_freshness" in failed(a)


def test_positions_unknown_fails_closed() -> None:
    a = run(context=make_context(positions=None))
    assert a.decision == "reject"
    assert {"position_data_freshness", "max_position_notional"} <= failed(a)


# ------------------------------------------------------------------ duplicates


def test_duplicate_within_window() -> None:
    recent = {"cid_1": NOW - timedelta(seconds=10)}
    only_fails("duplicate_order", context=make_context(recent_order_keys=recent))


def test_duplicate_window_boundary() -> None:
    at_cutoff = {"cid_1": NOW - timedelta(seconds=3600)}
    only_fails("duplicate_order", context=make_context(recent_order_keys=at_cutoff))
    older = {"cid_1": NOW - timedelta(seconds=3601)}
    assert run(context=make_context(recent_order_keys=older)).decision == "approve"


def test_duplicate_of_working_order() -> None:
    ctx = make_context(open_orders=(make_order("buy", "0.001", client_order_id="cid_1"),))
    assert "duplicate_order" in failed(run(context=ctx))


def test_recent_keys_unknown_fails_closed() -> None:
    only_fails("duplicate_order", context=make_context(recent_order_keys=None))


def test_open_orders_unknown_fails_closed() -> None:
    a = run(context=make_context(open_orders=None))
    assert a.decision == "reject"
    assert {"duplicate_order", "max_position_notional"} <= failed(a)


# ------------------------------------------------------------------ order validation


@pytest.mark.parametrize("qty", ["0", "-0.05", "0.000"])
def test_non_positive_quantity(qty: str) -> None:
    a = run(make_request(quantity=qty))
    assert a.decision == "reject"
    assert "order_quantity_positive" in failed(a)


def test_quantity_bounds() -> None:
    assert check(run(make_request(quantity="0.001")), "order_quantity_bounds").passed
    policy = make_policy(
        instruments={
            BTC: {"tick_size": "0.10", "lot_size": "0.001", "min_qty": "0.002", "max_qty": "0.05"}
        }
    )
    assert check(run(make_request(quantity="0.05"), policy=policy), "order_quantity_bounds").passed
    only_fails("order_quantity_bounds", request=make_request(quantity="0.051"), policy=policy)
    only_fails("order_quantity_bounds", request=make_request(quantity="0.001"), policy=policy)


def test_lot_size() -> None:
    only_fails("order_lot_size", request=make_request(quantity="0.0505"))


def test_limit_order_requires_price() -> None:
    a = run(make_request(limit_price=None))
    assert a.decision == "reject"
    assert {"order_price_fields", "order_tick_size", "price_band"} <= failed(a)


def test_market_order_must_not_carry_price() -> None:
    only_fails("order_price_fields", request=make_request(order_type="market"))


def test_market_order_baseline_approves() -> None:
    a = run(make_request(order_type="market", limit_price=None))
    assert a.decision == "approve", failed(a)
    assert check(a, "price_band").observed is None


def test_tick_size() -> None:
    assert run(make_request(limit_price="49999.9")).decision == "approve"
    only_fails("order_tick_size", request=make_request(limit_price="49999.95"))


def test_price_band_boundary() -> None:
    assert run(make_request(limit_price="50500.0")).decision == "approve"  # exactly 1 %
    assert run(make_request(limit_price="49500.0")).decision == "approve"
    only_fails("price_band", request=make_request(limit_price="50500.1"))
    a = run(make_request(limit_price="49499.9"))
    assert failed(a) == {"price_band"}


# ------------------------------------------------------------------ reduce-only


def test_reduce_only_without_position_fails() -> None:
    req = make_request(side="sell", reduce_only=True, limit_price="50000.0")
    ctx = make_context(stop_loss_price=Decimal("51000"))
    only_fails("reduce_only_consistency", request=req, context=ctx)


def test_reduce_only_partial_close_passes() -> None:
    ctx = make_context(positions=(make_position("0.1"),))
    req = make_request(side="sell", reduce_only=True)
    a = run(req, ctx)
    assert a.decision == "approve", failed(a)


def test_reduce_only_full_close_passes_flip_fails() -> None:
    ctx = make_context(positions=(make_position("0.1"),))
    assert run(make_request(side="sell", reduce_only=True, quantity="0.1"), ctx).decision == (
        "approve"
    )
    a = run(make_request(side="sell", reduce_only=True, quantity="0.101"), ctx)
    assert "reduce_only_consistency" in failed(a)


def test_reduce_only_same_direction_fails() -> None:
    ctx = make_context(positions=(make_position("0.1"),))
    a = run(make_request(side="buy", reduce_only=True), ctx)
    assert "reduce_only_consistency" in failed(a)


def test_reduce_only_counts_other_working_orders() -> None:
    ctx = make_context(
        positions=(make_position("0.1"),),
        open_orders=(make_order("sell", "0.06"),),
    )
    a = run(make_request(side="sell", reduce_only=True, quantity="0.05"), ctx)
    assert "reduce_only_consistency" in failed(a)
    ok = make_context(
        positions=(make_position("0.1"),),
        open_orders=(make_order("sell", "0.06", filled="0.01"),),
    )
    assert run(make_request(side="sell", reduce_only=True, quantity="0.05"), ok).decision == (
        "approve"
    )


def test_reduce_only_short_cover() -> None:
    ctx = make_context(positions=(make_position("-0.1"),))
    req = make_request(side="buy", reduce_only=True, quantity="0.04")
    assert run(req, ctx).decision == "approve"


# ------------------------------------------------------------------ notional / exposure


def test_order_notional_boundary() -> None:
    policy = make_policy(max_order_notional_quote="2500")
    assert run(make_request(quantity="0.05"), policy=policy).decision == "approve"
    only_fails("max_order_notional", request=make_request(quantity="0.051"), policy=policy)


def test_position_notional_uses_min_of_policy_and_permission() -> None:
    # permission cap 8000 < policy 10000; existing 0.11 BTC (5500) + 0.05 (2500) = 8000
    ctx = make_context(positions=(make_position("0.11"),))
    a = run(make_request(quantity="0.05"), ctx)
    assert a.decision == "approve", failed(a)
    assert check(a, "max_position_notional").limit == "8000.0"
    only_fails("max_position_notional", request=make_request(quantity="0.051"), context=ctx)


def test_position_notional_policy_cap() -> None:
    policy = make_policy(max_position_notional_quote="5000")
    ctx = make_context(positions=(make_position("0.05"),))
    assert run(make_request(quantity="0.05"), ctx, policy).decision == "approve"
    only_fails(
        "max_position_notional", request=make_request(quantity="0.051"), context=ctx, policy=policy
    )


def test_position_notional_counts_working_orders_worst_case() -> None:
    ctx = make_context(
        positions=(make_position("0.11"),), open_orders=(make_order("buy", "0.001"),)
    )
    only_fails("max_position_notional", request=make_request(quantity="0.05"), context=ctx)


def test_portfolio_exposure_boundary() -> None:
    policy = make_policy(max_portfolio_exposure_quote="12000")
    ctx = make_context(positions=(make_position("3", "ETHUSDT"),), market=quotes(ETHUSDT="3000"))
    assert run(make_request(quantity="0.06"), ctx, policy).decision == "approve"
    only_fails(
        "max_portfolio_exposure", request=make_request(quantity="0.061"), context=ctx, policy=policy
    )


def test_short_positions_count_as_gross_exposure() -> None:
    policy = make_policy(max_portfolio_exposure_quote="12000")
    ctx = make_context(positions=(make_position("-3", "ETHUSDT"),), market=quotes(ETHUSDT="3000"))
    only_fails(
        "max_portfolio_exposure", request=make_request(quantity="0.061"), context=ctx, policy=policy
    )


def test_leverage_boundary() -> None:
    eq = Decimal("1250")  # 2500 / 1250 = 2.0 == limit
    ctx = make_context(equity_quote=eq, peak_equity_quote=eq)
    assert run(context=ctx).decision == "approve"
    low = Decimal("1249.99")
    only_fails("max_leverage", context=make_context(equity_quote=low, peak_equity_quote=low))


def test_leverage_permission_cap() -> None:
    eq = Decimal("1250")
    ctx = make_context(
        equity_quote=eq,
        peak_equity_quote=eq,
        permission=make_permission(max_leverage=1.5),
    )
    only_fails("max_leverage", context=ctx)


@pytest.mark.parametrize("equity", [None, Decimal("0"), Decimal("-5")])
def test_leverage_unknown_equity_fails_closed(equity: Decimal | None) -> None:
    a = run(context=make_context(equity_quote=equity))
    assert a.decision == "reject"
    assert {"max_leverage", "drawdown_halt"} <= failed(a)


def test_max_open_positions_boundary() -> None:
    small = {"ETHUSDT": "3000", "SOLUSDT": "200", "XRPUSDT": "2"}
    two = make_context(
        positions=(make_position("0.1", "ETHUSDT"), make_position("1", "SOLUSDT")),
        market=quotes(**small),
    )
    assert run(context=two).decision == "approve"
    three = make_context(
        positions=(
            make_position("0.1", "ETHUSDT"),
            make_position("1", "SOLUSDT"),
            make_position("10", "XRPUSDT"),
        ),
        market=quotes(**small),
    )
    only_fails("max_open_positions", context=three)
    # adding to an existing position does not open a new one
    three_incl_btc = make_context(
        positions=(
            make_position("0.1", "ETHUSDT"),
            make_position("1", "SOLUSDT"),
            make_position("0.01"),
        ),
        market=quotes(**small),
    )
    assert run(context=three_incl_btc).decision == "approve"


def test_working_order_counts_as_open_position() -> None:
    ctx = make_context(
        positions=(make_position("0.1", "ETHUSDT"), make_position("1", "SOLUSDT")),
        open_orders=(make_order("buy", "1", symbol="XRPUSDT"),),
        market=quotes(ETHUSDT="3000", SOLUSDT="200", XRPUSDT="2"),
    )
    only_fails("max_open_positions", context=ctx)


# ------------------------------------------------------------------ daily loss / drawdown


def test_daily_loss_boundary() -> None:
    assert run(context=make_context(day_pnl_quote=Decimal("-500"))).decision == "approve"
    only_fails("max_daily_loss", context=make_context(day_pnl_quote=Decimal("-500.01")))
    assert run(context=make_context(day_pnl_quote=Decimal("900"))).decision == "approve"


@pytest.mark.parametrize(
    "override",
    [
        {"day_pnl_quote": None},
        {"day_pnl_utc_date": None},
        {"day_pnl_utc_date": (NOW - timedelta(days=1)).date()},
    ],
)
def test_daily_loss_unknown_or_wrong_day_fails_closed(override: dict[str, Any]) -> None:
    only_fails("max_daily_loss", context=make_context(**override))


def test_daily_loss_breach_allows_exposure_reducing() -> None:
    ctx = make_context(day_pnl_quote=Decimal("-800"), positions=(make_position("0.1"),))
    a = run(make_request(side="sell", reduce_only=True), ctx)
    assert a.decision == "approve", failed(a)


def test_drawdown_reduce_only_boundary() -> None:
    peak = Decimal("10000")
    at = make_context(equity_quote=Decimal("9000"), peak_equity_quote=peak)
    assert run(context=at).decision == "approve"
    over = make_context(equity_quote=Decimal("8999.99"), peak_equity_quote=peak)
    only_fails("drawdown_reduce_only", context=over)


def test_drawdown_halt_boundary() -> None:
    peak = Decimal("10000")
    at = make_context(equity_quote=Decimal("8000"), peak_equity_quote=peak)
    assert failed(run(context=at)) == {"drawdown_reduce_only"}
    over = make_context(equity_quote=Decimal("7999.99"), peak_equity_quote=peak)
    assert failed(run(context=over)) == {"drawdown_reduce_only", "drawdown_halt"}


def test_drawdown_allows_exposure_reducing() -> None:
    ctx = make_context(
        equity_quote=Decimal("5000"),
        peak_equity_quote=Decimal("10000"),
        positions=(make_position("0.1"),),
    )
    assert run(make_request(side="sell", reduce_only=True), ctx).decision == "approve"


@pytest.mark.parametrize(
    "override",
    [
        {"peak_equity_quote": None},
        {"peak_equity_quote": Decimal("9000")},  # peak below equity: inconsistent
    ],
)
def test_drawdown_inconsistent_inputs_fail_closed(override: dict[str, Any]) -> None:
    a = run(context=make_context(**override))
    assert {"drawdown_reduce_only", "drawdown_halt"} <= failed(a)


# ------------------------------------------------------------------ stop-loss


def test_stop_loss_not_required() -> None:
    ctx = make_context(stop_loss_price=None)
    assert run(context=ctx, policy=make_policy(require_stop_loss=False)).decision == "approve"


def test_stop_loss_required_missing() -> None:
    only_fails("stop_loss", context=make_context(stop_loss_price=None))


@pytest.mark.parametrize("stop", ["50000.0", "50001"])
def test_stop_loss_wrong_side_for_buy(stop: str) -> None:
    only_fails("stop_loss", context=make_context(stop_loss_price=Decimal(stop)))


def test_stop_loss_for_sell_must_be_above() -> None:
    req = make_request(side="sell")
    only_fails("stop_loss", request=req, context=make_context(stop_loss_price=Decimal("49000")))
    assert run(req, make_context(stop_loss_price=Decimal("51000"))).decision == "approve"


def test_stop_loss_not_required_for_exposure_reducing() -> None:
    ctx = make_context(stop_loss_price=None, positions=(make_position("0.1"),))
    assert run(make_request(side="sell", reduce_only=True), ctx).decision == "approve"


# ------------------------------------------------------------------ fail-closed sweep


@pytest.mark.parametrize(
    "field",
    [
        "equity_quote",
        "peak_equity_quote",
        "day_pnl_quote",
        "day_pnl_utc_date",
        "positions",
        "open_orders",
        "recent_order_keys",
        "exchange_connected",
        "kill_switch_engaged",
        "permission",
        "approval",
        "stop_loss_price",
    ],
)
def test_any_missing_input_rejects(field: str) -> None:
    ctx = make_context(**{field: None})
    assert run(context=ctx).decision == "reject"


def test_settings_default_reads_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QUANTLAB_LIVE_TRADING_ENABLED", raising=False)
    req = make_request(mode="live")
    ctx = make_context(
        permission=make_permission(mode="live"),
        approval=make_approval(stage_to="controlled_live_eligible", stage_from="human_approval"),
    )
    a = evaluate(req, ctx, make_policy())  # settings from environment: live disabled
    assert a.decision == "reject"
    assert failed(a) == {"live_trading_enabled"}
    assert settings().live_trading_enabled is False

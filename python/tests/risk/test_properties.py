"""Property tests (hypothesis) for the pre-trade guard. All inputs are SYNTHETIC.

The invariants are checked against an independent, simplified model of exposure so a bug in
the guard's own projection cannot hide itself.
"""

from __future__ import annotations

import dataclasses
import random
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from quantlab.contracts import to_payload
from quantlab.contracts.generated.risk_assessment_schema import RiskAssessment
from quantlab.risk import MarketQuote, RiskContext
from tests.risk.factories import (
    BTC,
    MARK,
    NOW,
    key,
    make_approval,
    make_context,
    make_order,
    make_permission,
    make_policy,
    make_position,
    make_request,
    run,
)

POLICY = make_policy()
LOT = Decimal("0.001")
ETH_MARK = Decimal("3000")
POSITION_CAP = Decimal("8000")  # min(policy 10000, permission 8000)
LEVERAGE_CAP = Decimal("2")
EXPOSURE_CAP = Decimal("20000")


@dataclass(frozen=True)
class Scenario:
    q: Decimal  # BTC net position
    open_buy: Decimal
    open_sell: Decimal
    eth: Decimal
    side: str
    qty: Decimal
    reduce_only: bool
    order_type: str
    limit_offset_ticks: int
    equity: Decimal
    peak_extra: Decimal
    day_pnl: Decimal
    kill_switch: bool
    duplicate: bool
    live: bool

    @property
    def signed(self) -> Decimal:
        return self.qty if self.side == "buy" else -self.qty

    def evaluate(self, live_flag: bool = False) -> RiskAssessment:
        positions = []
        if self.q:
            positions.append(make_position(str(self.q)))
        if self.eth:
            positions.append(make_position(str(self.eth), "ETHUSDT"))
        orders = []
        if self.open_buy:
            orders.append(make_order("buy", str(self.open_buy), client_order_id="ob"))
        if self.open_sell:
            orders.append(make_order("sell", str(self.open_sell), client_order_id="os"))
        price = None
        if self.order_type == "limit":
            price = str(MARK + Decimal("0.1") * self.limit_offset_ticks)
        mode = "live" if self.live else "paper"
        req = make_request(
            side=self.side,
            quantity=str(self.qty),
            reduce_only=self.reduce_only,
            order_type=self.order_type,
            limit_price=price,
            mode=mode,
        )
        ctx = make_context(
            positions=tuple(positions),
            open_orders=tuple(orders),
            market={
                BTC: MarketQuote(MARK, NOW - timedelta(seconds=1)),
                key("ETHUSDT"): MarketQuote(ETH_MARK, NOW - timedelta(seconds=1)),
            },
            equity_quote=self.equity,
            peak_equity_quote=self.equity + self.peak_extra,
            day_pnl_quote=self.day_pnl,
            kill_switch_engaged=self.kill_switch,
            recent_order_keys={"cid_1": NOW - timedelta(seconds=5)} if self.duplicate else {},
            stop_loss_price=Decimal("40000") if self.side == "buy" else Decimal("60000"),
        )
        if self.live:
            ctx = make_context_live(ctx)
        return run(req, ctx, POLICY, live=live_flag)

    def strictly_reduces(self) -> bool:
        after = self.q + self.signed
        return (
            self.q != 0 and abs(after) < abs(self.q) and (after == 0 or (after > 0) == (self.q > 0))
        )


def make_context_live(ctx: RiskContext) -> RiskContext:
    return dataclasses.replace(
        ctx,
        permission=make_permission(mode="live"),
        approval=make_approval(stage_from="human_approval", stage_to="controlled_live_eligible"),
    )


def lots(lo: int, hi: int) -> st.SearchStrategy[Decimal]:
    return st.integers(lo, hi).map(lambda n: LOT * n)


scenarios = st.builds(
    Scenario,
    q=lots(-200, 200),
    open_buy=st.one_of(st.just(Decimal(0)), lots(1, 50)),
    open_sell=st.one_of(st.just(Decimal(0)), lots(1, 50)),
    eth=st.integers(-3, 3).map(Decimal),
    side=st.sampled_from(["buy", "sell"]),
    qty=lots(1, 200),
    reduce_only=st.booleans(),
    order_type=st.sampled_from(["market", "limit"]),
    limit_offset_ticks=st.integers(-6000, 6000),
    equity=st.integers(2000, 20000).map(Decimal),
    peak_extra=st.sampled_from([Decimal(0), Decimal(100), Decimal(1000), Decimal(6000)]),
    day_pnl=st.sampled_from(
        [Decimal(-800), Decimal(-500), Decimal(-100), Decimal(0), Decimal(300)]
    ),
    kill_switch=st.booleans(),
    duplicate=st.booleans(),
    live=st.just(False),
)

PROPS = settings(max_examples=300, deadline=None)


@PROPS
@given(scenarios)
def test_approved_never_exceeds_position_exposure_or_leverage(s: Scenario) -> None:
    a = s.evaluate()
    if a.decision != "approve":
        return
    if s.reduce_only:
        assert s.strictly_reduces()
        return
    btc_after = abs(s.q + s.signed) * MARK
    gross = btc_after + abs(s.eth) * ETH_MARK
    assert btc_after <= POSITION_CAP
    assert gross <= EXPOSURE_CAP
    assert gross / s.equity <= LEVERAGE_CAP


@PROPS
@given(scenarios)
def test_kill_switch_engaged_only_exposure_reducing_approved(s: Scenario) -> None:
    if not s.kill_switch:
        return
    a = s.evaluate()
    if a.decision == "approve":
        assert s.reduce_only and s.strictly_reduces()


@PROPS
@given(scenarios)
def test_breached_loss_or_drawdown_only_exposure_reducing_approved(s: Scenario) -> None:
    dd = s.peak_extra / (s.equity + s.peak_extra)
    breached = -s.day_pnl > Decimal(500) or dd > Decimal("0.10")
    if not breached:
        return
    a = s.evaluate()
    if a.decision == "approve":
        assert s.reduce_only and s.strictly_reduces()


@PROPS
@given(scenarios)
def test_duplicates_always_rejected(s: Scenario) -> None:
    if s.duplicate:
        assert s.evaluate().decision == "reject"


@settings(max_examples=60, deadline=None)
@given(scenarios.map(lambda s: Scenario(**{**s.__dict__, "live": True})))
def test_live_always_rejected_when_flag_off(s: Scenario) -> None:
    a = s.evaluate(live_flag=False)
    assert a.decision == "reject"
    assert "live_trading_enabled" in {c.check for c in a.checks if not c.passed}


@settings(max_examples=60, deadline=None)
@given(scenarios)
def test_deterministic(s: Scenario) -> None:
    assert to_payload(s.evaluate()) == to_payload(s.evaluate())


def test_random_sweep_exercises_both_outcomes() -> None:
    """Seeded sweep so the properties above are not vacuous: approvals do occur."""
    rng = random.Random(20261211)
    decisions = {"approve": 0, "reject": 0}
    for _ in range(300):
        s = Scenario(
            q=LOT * rng.randint(-100, 100),
            open_buy=Decimal(0),
            open_sell=Decimal(0),
            eth=Decimal(rng.randint(-1, 1)),
            side=rng.choice(["buy", "sell"]),
            qty=LOT * rng.randint(1, 120),
            reduce_only=rng.random() < 0.3,
            order_type=rng.choice(["market", "limit"]),
            limit_offset_ticks=rng.randint(-500, 500) * 10,
            equity=Decimal(rng.randint(5000, 15000)),
            peak_extra=Decimal(0),
            day_pnl=Decimal(0),
            kill_switch=rng.random() < 0.2,
            duplicate=False,
            live=False,
        )
        a = s.evaluate()
        decisions[a.decision] += 1
        if a.decision == "approve" and not s.reduce_only:
            assert abs(s.q + s.signed) * MARK <= POSITION_CAP
    assert decisions["approve"] >= 30, decisions
    assert decisions["reject"] >= 30, decisions

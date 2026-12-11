"""Cost model arithmetic: fees, slippage models, funding sign."""

from __future__ import annotations

import math
from decimal import Decimal

import pytest

from quantlab.sim import BTCUSDT_PERP, CostModel, MarketContext, SlippageParams

D = Decimal


def test_fees_taker_maker_and_rebate() -> None:
    cm = CostModel(5.0, 2.0, "fixed_bps", 0.0, True)
    assert cm.fee(D("2"), D("50000"), "taker") == D("50")  # 2*50000*5/1e4
    assert cm.fee(D("-2"), D("50000"), "maker") == D("20")  # |qty|
    rebate = CostModel(5.0, -0.5, "fixed_bps", 0.0, True)
    assert rebate.fee(D("1"), D("10000"), "maker") == D("-0.5")


def test_fixed_slippage_price_direction_and_tick_rounding() -> None:
    cm = CostModel(0.0, 0.0, "fixed_bps", 3.0, True)
    q = cm.slippage(1000.0, None)
    assert q.bps == 3.0 and not q.fallback
    assert cm.slipped_price(D("10000"), "buy", 3.0) == D("10003.0000")
    assert cm.slipped_price(D("10000"), "sell", 3.0) == D("9997.0000")
    # 30000 * 1.00025 = 30007.5 -> buy rounds UP to the 0.1 tick, sell rounds DOWN
    assert cm.slipped_price(D("30000"), "buy", 2.5, BTCUSDT_PERP) == D("30007.5")
    assert cm.slipped_price(D("30000.03"), "buy", 0.0, BTCUSDT_PERP) == D("30000.1")
    assert cm.slipped_price(D("30000.07"), "sell", 0.0, BTCUSDT_PERP) == D("30000.0")


def test_volatility_scaled_slippage_uses_decision_time_atr() -> None:
    cm = CostModel(0.0, 0.0, "volatility_scaled", 2.0, True, SlippageParams(vol_coeff=0.02))
    q = cm.slippage(1e6, MarketContext(atr_pct=0.006, quote_volume=None))
    assert q.bps == pytest.approx(2.0 + 0.02 * 60.0)
    fb = cm.slippage(1e6, MarketContext(atr_pct=None))
    assert fb.bps == 2.0 and fb.fallback


def test_spread_plus_impact_square_root_law() -> None:
    cm = CostModel(0.0, 0.0, "spread_plus_impact", 1.0, True, SlippageParams(impact_coeff=1.0))
    q = cm.slippage(1e6, MarketContext(atr_pct=0.005, quote_volume=1e8))
    assert q.bps == pytest.approx(1.0 + 50.0 * math.sqrt(0.01))
    assert cm.slippage(1e6, MarketContext(atr_pct=0.005, quote_volume=0.0)).fallback


@pytest.mark.parametrize(
    ("qty", "rate", "paid"),
    [
        ("1", "0.0001", "5"),
        ("-1", "0.0001", "-5"),
        ("1", "-0.0002", "-10"),
        ("-2", "-0.0001", "10"),
    ],
)
def test_funding_sign_longs_pay_when_positive(qty: str, rate: str, paid: str) -> None:
    cm = CostModel(0.0, 0.0, "fixed_bps", 0.0, True)
    assert cm.funding_payment(D(qty), D("50000"), D(rate)) == D(paid)


def test_funding_disabled() -> None:
    cm = CostModel(0.0, 0.0, "fixed_bps", 0.0, False)
    assert cm.funding_payment(D("1"), D("50000"), D("0.001")) == 0


def test_assumptions_roundtrip_records_slippage_params() -> None:
    cm = CostModel.from_assumptions(
        {
            "taker_fee_bps": 5,
            "maker_fee_bps": 2,
            "slippage_model": "volatility_scaled",
            "slippage_bps": 2,
            "include_funding": True,
            "notes": None,
        }
    )
    a = cm.assumptions()
    assert a["slippage_model"] == "volatility_scaled" and "vol_coeff" in a["notes"]
    assert cm.config()["slippage_params"] == {"vol_coeff": 0.02, "impact_coeff": 1.0}
    with pytest.raises(ValueError):
        CostModel(-1.0, 0.0, "fixed_bps", 0.0, True)

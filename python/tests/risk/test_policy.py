"""Risk policy parsing/validation (pure)."""

from __future__ import annotations

import dataclasses
from decimal import Decimal
from typing import Any

import pytest

from quantlab.risk import PolicyValidationError, RiskLimits, RiskPolicy
from tests.risk.factories import BTC, limits_doc, make_policy


def test_roundtrip_and_hash_stable() -> None:
    limits = RiskLimits.from_json(limits_doc())
    again = RiskLimits.from_json(limits.to_json())
    assert again == limits
    assert again.content_hash == limits.content_hash
    assert limits.max_leverage == Decimal("2")
    assert limits.to_json()["instruments"][BTC]["tick_size"] == "0.10"


def test_policy_document_roundtrip() -> None:
    policy = make_policy()
    assert RiskPolicy.from_json(policy.to_json()) == policy


def test_policy_document_hash_tamper_detected() -> None:
    doc = make_policy().to_json()
    doc["limits"]["max_leverage"] = "5"
    with pytest.raises(PolicyValidationError, match="limits_hash"):
        RiskPolicy.from_json(doc)


def test_limits_are_frozen() -> None:
    limits = RiskLimits.from_json(limits_doc())
    with pytest.raises(dataclasses.FrozenInstanceError):
        limits.max_leverage = Decimal("10")  # type: ignore[misc]


def test_different_limits_different_hash() -> None:
    a = RiskLimits.from_json(limits_doc())
    b = RiskLimits.from_json(limits_doc(max_leverage="3"))
    assert a.content_hash != b.content_hash


@pytest.mark.parametrize(
    "override",
    [
        {"max_leverage": 2.0},  # float rejected
        {"max_leverage": "abc"},
        {"max_leverage": "0"},
        {"max_leverage": "-1"},
        {"max_leverage": "NaN"},
        {"max_leverage": True},
        {"max_open_positions": 0},
        {"max_open_positions": "3"},
        {"allowed_modes": []},
        {"allowed_modes": ["backtest"]},
        {"instruments": {}},
        {
            "instruments": {
                "BTCUSDT": {"tick_size": "1", "lot_size": "1", "min_qty": "1", "max_qty": "2"}
            }
        },
        {"instruments": {BTC: {"tick_size": "1", "lot_size": "1", "min_qty": "3", "max_qty": "2"}}},
        {"instruments": {BTC: {"tick_size": "1", "lot_size": "1", "min_qty": "1"}}},
        {"drawdown_reduce_only_fraction": "0.3", "drawdown_halt_fraction": "0.2"},
        {"drawdown_halt_fraction": "1"},
        {"max_price_deviation_fraction": "1"},
        {"max_position_notional_quote": "30000"},  # above portfolio exposure
        {"require_stop_loss": "yes"},
        {"quote_asset": "usdt"},
        {"unknown_limit": 1},
        {"max_data_age_seconds": 0},
    ],
)
def test_invalid_limits_rejected(override: dict[str, Any]) -> None:
    with pytest.raises(PolicyValidationError):
        RiskLimits.from_json(limits_doc(**override))


def test_missing_key_rejected() -> None:
    doc = limits_doc()
    del doc["max_daily_loss_quote"]
    with pytest.raises(PolicyValidationError, match="missing"):
        RiskLimits.from_json(doc)


def test_reduce_only_equal_to_halt_allowed() -> None:
    RiskLimits.from_json(
        limits_doc(drawdown_reduce_only_fraction="0.2", drawdown_halt_fraction="0.2")
    )


@pytest.mark.parametrize("policy_id", ["", "Core", "has space", "x" * 101])
def test_invalid_policy_id(policy_id: str) -> None:
    with pytest.raises(PolicyValidationError):
        make_policy(policy_id=policy_id)


def test_version_must_be_positive() -> None:
    with pytest.raises(PolicyValidationError):
        make_policy(version=0)

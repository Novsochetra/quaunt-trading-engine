import json
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from quantlab.common.paths import contracts_dir
from quantlab.common.provenance import provenance
from quantlab.contracts import (
    CONTRACTS,
    ContractValidationError,
    from_payload,
    model_for,
    to_payload,
    validate_payload,
)
from quantlab.contracts.codegen import main as codegen_main
from quantlab.contracts.generated.market_regime_schema import MarketRegime
from quantlab.contracts.generated.strategy_approval_schema import StrategyApproval

INSTR = {
    "symbol": "BTCUSDT",
    "base_asset": "BTC",
    "quote_asset": "USDT",
    "venue": "binance",
    "market_type": "usdm_perp",
}


def prov() -> dict[str, Any]:
    return provenance("engine04.regime.test", "1.0.0")


def test_all_schemas_are_valid_draft_2020_12() -> None:
    for path in contracts_dir().glob("*.schema.json"):
        Draft202012Validator.check_schema(json.loads(path.read_text()))


def test_every_contract_has_versioned_provenance() -> None:
    assert len(CONTRACTS) >= 30
    for title in CONTRACTS:
        schema = json.loads(
            next(
                p
                for p in contracts_dir().glob("*.schema.json")
                if json.loads(p.read_text())["title"] == title
            ).read_text()
        )
        assert "schema_version" in schema["required"], title
        assert "provenance" in schema["required"], title
        assert schema["additionalProperties"] is False, title
        assert model_for(title).__name__ == title


def test_generated_models_are_up_to_date() -> None:
    assert codegen_main(["--check"]) == 0


def regime_payload(**overrides: Any) -> dict[str, Any]:
    p = {
        "schema_version": "1.0.0",
        "regime_id": "rg_1",
        "instrument": INSTR,
        "timeframe": "1h",
        "feature_timestamp": "2024-01-01T10:00:00Z",
        "classified_at": "2024-01-01T10:00:05Z",
        "regime_label": "bullish_low_vol",
        "trend_state": "bullish",
        "volatility_state": "low",
        "momentum_state": "positive",
        "liquidity_state": "unavailable",
        "derivatives_positioning": {
            "funding_rate_zscore": None,
            "open_interest_change_pct": None,
            "status": "unavailable",
        },
        "confidence": None,
        "confidence_calibrated": False,
        "model": {"model_id": "rules", "model_version": "1.0.0", "model_type": "rule_based"},
        "features": [],
        "provenance": prov(),
    }
    p.update(overrides)
    return p


def test_roundtrip_and_default_schema_version() -> None:
    model = from_payload(MarketRegime, regime_payload())
    assert model.schema_version == "1.0.0"
    assert to_payload(model)["feature_timestamp"] == "2024-01-01T10:00:00Z"


def test_non_utc_timestamp_rejected() -> None:
    with pytest.raises(ContractValidationError):
        validate_payload(
            "MarketRegime", regime_payload(feature_timestamp="2024-01-01T10:00:00+02:00")
        )


def test_unknown_field_rejected() -> None:
    with pytest.raises(ContractValidationError):
        validate_payload("MarketRegime", regime_payload(extra_field=1))


def approval(approver_type: str, stage_to: str, decision: str = "approved") -> dict[str, Any]:
    return {
        "schema_version": "1.0.0",
        "approval_id": "ap_1",
        "strategy": {"strategy_id": "BTC-001", "strategy_version": "1.0.0"},
        "stage_from": "human_approval",
        "stage_to": stage_to,
        "decision": decision,
        "validation_report_id": "vr_1",
        "approver": {"type": approver_type, "id": "x"},
        "reason": "ok",
        "decided_at": "2024-01-01T00:00:00Z",
        "provenance": prov(),
    }


def test_ai_cannot_approve_and_live_requires_human() -> None:
    validate_payload("StrategyApproval", approval("human", "controlled_live_eligible"))
    with pytest.raises(ContractValidationError):
        validate_payload("StrategyApproval", approval("system", "controlled_live_eligible"))
    with pytest.raises(ContractValidationError):
        validate_payload("StrategyApproval", approval("ai", "paper_trading"))
    validate_payload("StrategyApproval", approval("ai", "paper_trading", decision="rejected"))
    # Pydantic alone would accept this; to_payload enforces the canonical schema.
    model = StrategyApproval.model_validate(approval("ai", "paper_trading"))
    with pytest.raises(ContractValidationError):
        to_payload(model)

"""Specification validation (no DB)."""

from __future__ import annotations

import pytest

from quantlab.contracts import ContractValidationError
from quantlab.strategy.spec import (
    SpecValidationError,
    builtin_spec,
    builtin_spec_paths,
    effective_params,
    params_hash,
    semantic_hash,
    validate_spec,
)
from tests.strategy.conftest import make_spec, spec_doc


@pytest.mark.parametrize("path", builtin_spec_paths(), ids=lambda p: p.stem)
def test_builtin_specs_valid_and_every_parameter_has_rationale(path) -> None:  # type: ignore[no-untyped-def]
    spec = builtin_spec(path.stem)
    validate_spec(spec)
    assert spec.stage == "research_candidate"
    for p in spec.parameters:
        assert p.rationale.strip()
        if p.research_ref is None:  # honest label for un-researched thresholds
            assert (
                "not optimized" in p.rationale
                or "not fitted" in p.rationale
                or "baseline" in p.rationale
                or "benchmark" in p.rationale
                or "symmetric" in p.rationale
            )


def test_registration_stage_must_be_research_candidate() -> None:
    with pytest.raises(SpecValidationError, match="no self-approval"):
        validate_spec(make_spec(stage="paper_trading"))


def test_code_ref_outside_strategy_package_refused() -> None:
    doc = spec_doc()
    doc["code_ref"] = {"module": "os", "entrypoint": "system", "code_commit": None}
    with pytest.raises(SpecValidationError, match="must be under"):
        validate_spec(make_spec(code_ref=doc["code_ref"]))


def test_missing_required_parameter_and_inconsistencies_refused() -> None:
    doc = spec_doc()
    with pytest.raises(SpecValidationError, match="missing"):
        validate_spec(
            make_spec(parameters=[p for p in doc["parameters"] if p["name"] != "atr_stop_mult"])
        )
    with pytest.raises(SpecValidationError, match="max_holding"):
        validate_spec(make_spec(max_holding_bars=24))
    with pytest.raises(SpecValidationError, match="stop_loss"):
        validate_spec(make_spec(stop_loss={"type": "atr_multiple", "value": 3.0}))
    inst = {**doc["instrument"], "market_type": "spot"}
    with pytest.raises(SpecValidationError, match="spot"):
        validate_spec(make_spec(instrument=inst))


def test_empty_rationale_rejected_by_contract() -> None:
    doc = spec_doc()
    doc["parameters"][0]["rationale"] = ""
    with pytest.raises(ContractValidationError):
        make_spec(parameters=doc["parameters"])


def test_derived_version_needs_reason_and_higher_semver() -> None:
    with pytest.raises(SpecValidationError, match="change_reason"):
        validate_spec(make_spec(version="1.1.0", parent_version="1.0.0", change_reason=" "))
    with pytest.raises(SpecValidationError, match="greater"):
        validate_spec(make_spec(version="1.0.0", parent_version="1.0.0", change_reason="x"))


def test_overrides_and_hashes() -> None:
    spec = builtin_spec("BTC-001")
    p = effective_params(
        spec, [{"name": "atr_stop_mult", "value": 3.0, "rationale": "r", "research_ref": None}]
    )
    assert p["atr_stop_mult"] == 3.0
    assert params_hash(p) != params_hash(effective_params(spec))
    with pytest.raises(SpecValidationError):
        effective_params(
            spec, [{"name": "nope", "value": 1, "rationale": "r", "research_ref": None}]
        )
    with pytest.raises(SpecValidationError):
        effective_params(
            spec, [{"name": "allow_short", "value": 1, "rationale": "r", "research_ref": None}]
        )
    # semantic hash ignores provenance / commit but not parameters
    assert semantic_hash(spec) == semantic_hash(builtin_spec("BTC-001"))

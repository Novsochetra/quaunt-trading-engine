"""Registry, versioning, immutability, rejection and the no-self-approval guarantees (DB)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import psycopg
import pytest

import quantlab.strategy as pkg
from quantlab.common import contract_store
from quantlab.contracts.generated.strategy_specification_schema import StrategySpecification
from quantlab.strategy import registry
from quantlab.strategy.candidates import REQUESTABLE_STAGES, SelfApprovalError, create_candidate
from quantlab.strategy.features import register_strategy_features
from quantlab.strategy.spec import SpecValidationError
from tests.strategy.conftest import make_spec

pytestmark = pytest.mark.integration
ACTOR = "human:tester"


def test_register_idempotent_and_published(tdb: psycopg.Connection[Any]) -> None:
    spec = make_spec(strategy_id="TST-001")
    assert registry.register(tdb, spec, ACTOR) is True
    assert registry.register(tdb, make_spec(strategy_id="TST-001"), ACTOR) is False
    got = registry.get_spec(tdb, "TST-001", "1.0.0")
    assert got is not None and got.name == spec.name
    assert contract_store.get(tdb, StrategySpecification, "TST-001@1.0.0") is not None
    n = tdb.execute(
        "SELECT count(*) AS n FROM strategy_parameters WHERE strategy_id='TST-001'"
    ).fetchone()
    assert n is not None and n["n"] == len(spec.parameters)
    assert register_strategy_features(tdb) is not None


def test_versions_are_immutable(tdb: psycopg.Connection[Any]) -> None:
    registry.register(tdb, make_spec(strategy_id="TST-001"), ACTOR)
    changed = make_spec(strategy_id="TST-001", name="something else")
    with pytest.raises(registry.ImmutableVersionError):
        registry.register(tdb, changed, ACTOR)
    with pytest.raises(psycopg.errors.RaiseException), tdb.transaction():
        tdb.execute("UPDATE strategy_versions SET change_reason='x' WHERE strategy_id='TST-001'")
    with pytest.raises(psycopg.errors.RaiseException), tdb.transaction():
        tdb.execute("UPDATE strategy_parameters SET value='5' WHERE strategy_id='TST-001'")


def test_new_version_requires_parent_and_reason(tdb: psycopg.Connection[Any]) -> None:
    registry.register(tdb, make_spec(strategy_id="TST-001"), ACTOR)
    with pytest.raises(SpecValidationError, match="parent_version"):
        registry.register(tdb, make_spec(strategy_id="TST-001", version="1.1.0"), ACTOR)
    with pytest.raises(SpecValidationError, match="change_reason"):
        registry.derive_version(tdb, "TST-001", "1.0.0", "1.1.0", "  ", ACTOR)
    new = registry.derive_version(
        tdb,
        "TST-001",
        "1.0.0",
        "1.1.0",
        "wider stop to test stop sensitivity",
        ACTOR,
        parameter_changes={"atr_stop_mult": (3.0, "sensitivity probe, not optimized", None)},
    )
    assert new.parent_version is not None and new.parent_version.root == "1.0.0"
    assert new.stop_loss is not None and new.stop_loss.value == 3.0
    old = registry.get_spec(tdb, "TST-001", "1.0.0")
    assert old is not None and {p.name: p.value for p in old.parameters}["atr_stop_mult"] == 2.0
    assert registry.latest_version(tdb, "TST-001") == "1.1.0"
    with pytest.raises(SpecValidationError):
        registry.derive_version(
            tdb, "TST-001", "1.0.0", "1.2.0", "x", ACTOR, spec_changes={"stage": "paper_trading"}
        )


def test_rejected_version_is_preserved(tdb: psycopg.Connection[Any]) -> None:
    registry.register(tdb, make_spec(strategy_id="TST-001"), ACTOR)
    registry.reject_version(
        tdb, "TST-001", "1.0.0", "negative net expectancy after costs", ACTOR, {"run_ids": ["bt_x"]}
    )
    assert registry.get_spec(tdb, "TST-001", "1.0.0") is not None
    rows = registry.rejections(tdb, "TST-001")
    assert (
        rows[0]["reason"].startswith("negative")
        and registry.list_versions(tdb, "TST-001")[0]["rejections"] == 1
    )
    with pytest.raises(ValueError):
        registry.reject_version(tdb, "TST-001", "1.0.0", " ", ACTOR)


def test_strategy_cannot_self_approve(tdb: psycopg.Connection[Any]) -> None:
    with pytest.raises(SpecValidationError, match="self-approval"):
        registry.register(
            tdb, make_spec(strategy_id="TST-002", stage="controlled_live_eligible"), ACTOR
        )
    registry.register(tdb, make_spec(strategy_id="TST-001"), ACTOR)
    for stage in (
        "out_of_sample_validation",
        "paper_trading",
        "human_approval",
        "controlled_live_eligible",
    ):
        with pytest.raises(SelfApprovalError):
            create_candidate(tdb, "TST-001", "1.0.0", ["bt_x"], requested_stage=stage)
    # the DB refuses it too, and no stage column exists to update
    with pytest.raises(psycopg.errors.CheckViolation), tdb.transaction():
        tdb.execute(
            """INSERT INTO strategy_candidates (candidate_id, strategy_id, version, requested_stage,
                   parameter_trials, payload, created_by)
               VALUES ('c', 'TST-001', '1.0.0', 'paper_trading', 1, '{}', 'x')"""
        )
    with pytest.raises(psycopg.errors.CheckViolation), tdb.transaction():
        tdb.execute(
            "INSERT INTO strategy_versions (strategy_id, version, registered_stage, spec, semantic_hash, code_module, code_entrypoint, created_by) VALUES ('TST-001','9.0.0','paper_trading','{}','h','m','e','x')"
        )
    assert set(REQUESTABLE_STAGES) == {"exploratory_backtest", "methodology_review"}


def test_engine05_source_never_writes_approvals() -> None:
    """Static guard: Engine 05 code never writes approval/permission records or stages."""
    root = Path(pkg.__file__).parent
    for f in root.rglob("*.py"):
        text = f.read_text()
        assert "INSERT INTO strategy_approvals" not in text, f
        assert "UPDATE strategy_versions" not in text, f
        assert "TradingPermission" not in text and "StrategyApproval" not in text, f
        assert "quantlab.validation" not in text and "quantlab.risk" not in text, f


def test_invalid_actor_refused(tdb: psycopg.Connection[Any]) -> None:
    with pytest.raises(ValueError, match="actor"):
        registry.register(tdb, make_spec(strategy_id="TST-001"), "robot:x")

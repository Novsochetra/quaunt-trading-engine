"""Fixtures for Engine 05 tests."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest

from quantlab.common.datasets import DatasetStore
from quantlab.contracts.generated.strategy_specification_schema import StrategySpecification
from quantlab.strategy.spec import SPEC_DIR, spec_from_document


@pytest.fixture
def tdb(db: psycopg.Connection[Any]) -> Iterator[psycopg.Connection[Any]]:
    """Test DB connection inside an open transaction: nested ``conn.transaction()`` blocks
    become savepoints, so everything is rolled back after the test."""
    db.execute("SELECT 1")
    yield db


@pytest.fixture
def store(tmp_path: Path) -> DatasetStore:
    return DatasetStore(tmp_path / "data")


def spec_doc(builtin: str = "BTC-001", **changes: Any) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads((SPEC_DIR / f"{builtin}.json").read_text())
    doc.update(changes)
    return doc


def make_spec(builtin: str = "BTC-001", **changes: Any) -> StrategySpecification:
    return spec_from_document(spec_doc(builtin, **changes))

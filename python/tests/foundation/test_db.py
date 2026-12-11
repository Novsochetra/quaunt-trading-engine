from pathlib import Path
from typing import Any

import psycopg
import pytest

from quantlab.common.contract_store import ImmutableRecordError, audit, get, publish
from quantlab.common.db import MigrationError, discover_migrations, migrate
from quantlab.common.provenance import provenance
from quantlab.contracts.generated.research_question_schema import ResearchQuestion

pytestmark = pytest.mark.integration


def test_migrations_discovered_in_order() -> None:
    migs = discover_migrations()
    assert migs[0].name == "0001_foundation.sql"
    assert [m.version for m in migs] == sorted(m.version for m in migs)


def test_migrate_is_idempotent(database_url: str) -> None:
    assert migrate(database_url) == []


def test_modified_migration_detected(database_url: str, tmp_path: Path) -> None:
    for m in discover_migrations():
        (tmp_path / m.name).write_text(m.path.read_text())
    first = sorted(tmp_path.iterdir())[0]
    first.write_text(first.read_text() + "\n-- edited\n")
    with pytest.raises(MigrationError):
        migrate(database_url, tmp_path)


def question(desc: str = "d") -> ResearchQuestion:
    return ResearchQuestion.model_validate(
        {
            "question_id": "rq_1",
            "title": "Does compression precede expansion?",
            "description": desc,
            "observation": None,
            "status": "open",
            "priority": "high",
            "tags": [],
            "origin": "human",
            "ai_output_id": None,
            "review_status": "draft",
            "provenance": provenance("engine03.research.test", "1.0.0"),
        }
    )


def test_contract_store_idempotent_and_immutable(db: psycopg.Connection[Any]) -> None:
    q = question()
    assert publish(db, q) == "rq_1"
    assert publish(db, q) == "rq_1"
    got = get(db, ResearchQuestion, "rq_1")
    assert got is not None and got.title == q.title
    with pytest.raises(ImmutableRecordError):
        publish(db, question(desc="changed"))


def test_audit_log_append_only(db: psycopg.Connection[Any]) -> None:
    audit(db, actor_type="system", actor_id="t", action="test", subject_type="x", subject_id="1")
    with pytest.raises(psycopg.errors.RaiseException):
        db.execute("UPDATE audit_logs SET action='tampered'")

"""Kill switch: file override, DB transitions, actor rules, fail-closed on DB failure."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import psycopg
import pytest

from quantlab.common.db import connect
from quantlab.contracts.generated.common_schema import Actor
from quantlab.risk import (
    KILL_SWITCH_FILENAME,
    KillSwitchError,
    disengage,
    engage,
    engage_failsafe,
    engage_file,
    kill_switch_status,
    read_kill_switch,
)

HUMAN = Actor(type="human", id="alice")
SYSTEM = Actor(type="system", id="monitor")
AI = Actor(type="ai", id="claude")
UNREACHABLE = "postgresql://nobody:nothing@127.0.0.1:1/none"


# ------------------------------------------------------------------ no database needed


def test_no_connection_means_engaged(tmp_path: Path) -> None:
    st = read_kill_switch(None, tmp_path)
    assert st.engaged and st.source == "no_db" and st.db_engaged is None


def test_unreachable_database_means_engaged(tmp_path: Path) -> None:
    st = kill_switch_status(UNREACHABLE, tmp_path)
    assert st.engaged and st.source == "db_error"


def test_engage_failsafe_falls_back_to_file(tmp_path: Path) -> None:
    assert engage_failsafe(UNREACHABLE, tmp_path, SYSTEM, "db down drill") == "file"
    assert (tmp_path / KILL_SWITCH_FILENAME).exists()
    assert read_kill_switch(None, tmp_path).file_present


def test_engage_requires_reason(tmp_path: Path) -> None:
    with pytest.raises(KillSwitchError):
        engage_failsafe(UNREACHABLE, tmp_path, HUMAN, "  ")
    assert not (tmp_path / KILL_SWITCH_FILENAME).exists()


# ------------------------------------------------------------------ database


@pytest.mark.integration
def test_transitions_and_audit(db: psycopg.Connection[Any], tmp_path: Path) -> None:
    disengage(db, HUMAN, "test baseline")
    assert read_kill_switch(db, tmp_path).engaged is False

    engage(db, SYSTEM, "synthetic breach")
    st = read_kill_switch(db, tmp_path)
    assert st.engaged and st.source == "db" and st.actor == "system:monitor"
    assert st.reason == "synthetic breach"

    disengage(db, HUMAN, "reviewed, resuming")
    assert read_kill_switch(db, tmp_path).engaged is False

    rows = db.execute(
        "SELECT action, actor_type FROM audit_logs WHERE subject_type='risk_kill_switch' "
        "ORDER BY audit_id DESC LIMIT 3"
    ).fetchall()
    assert [(r["action"], r["actor_type"]) for r in rows] == [
        ("kill_switch.disengage", "human"),
        ("kill_switch.engage", "system"),
        ("kill_switch.disengage", "human"),
    ]


@pytest.mark.integration
def test_ai_may_engage_but_never_disengage(db: psycopg.Connection[Any], tmp_path: Path) -> None:
    engage(db, AI, "anomaly noticed")
    with pytest.raises(KillSwitchError):
        disengage(db, AI, "looks fine to me")
    with pytest.raises(KillSwitchError):
        disengage(db, SYSTEM, "auto resume")
    assert read_kill_switch(db, tmp_path).engaged


@pytest.mark.integration
def test_disengage_requires_reason(db: psycopg.Connection[Any]) -> None:
    with pytest.raises(KillSwitchError):
        disengage(db, HUMAN, "")


@pytest.mark.integration
def test_db_constraint_blocks_non_human_disengage(db: psycopg.Connection[Any]) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute(
            "INSERT INTO risk_kill_switch (engaged, reason, actor_type, actor_id, changed_at) "
            "VALUES (false, 'sneaky', 'ai', 'claude', now())"
        )


@pytest.mark.integration
def test_history_is_append_only(db: psycopg.Connection[Any]) -> None:
    engage(db, HUMAN, "drill")
    with pytest.raises(psycopg.errors.RaiseException):
        db.execute("UPDATE risk_kill_switch SET engaged = false")


@pytest.mark.integration
def test_file_overrides_db(db: psycopg.Connection[Any], tmp_path: Path) -> None:
    disengage(db, HUMAN, "baseline")
    engage_file(tmp_path, HUMAN, "manual override")
    st = read_kill_switch(db, tmp_path)
    assert st.engaged and st.source == "file" and st.db_engaged is False


@pytest.mark.integration
def test_db_error_means_engaged_and_does_not_poison_transaction(
    db: psycopg.Connection[Any], tmp_path: Path
) -> None:
    disengage(db, HUMAN, "baseline")
    db.execute("ALTER TABLE risk_kill_switch RENAME TO risk_kill_switch_moved")
    st = read_kill_switch(db, tmp_path)
    assert st.engaged and st.source == "db_error"
    db.execute("SELECT 1")  # outer transaction still usable (savepoint)


@pytest.mark.integration
def test_closed_connection_means_engaged(database_url: str, tmp_path: Path) -> None:
    conn = connect(database_url)
    conn.close()
    assert read_kill_switch(conn, tmp_path).engaged


@pytest.mark.integration
def test_engage_failsafe_commits_to_db(database_url: str, tmp_path: Path) -> None:
    try:
        assert engage_failsafe(database_url, tmp_path, SYSTEM, "committed drill") == "db"
        assert not (tmp_path / KILL_SWITCH_FILENAME).exists()
        st = kill_switch_status(database_url, tmp_path)
        assert st.engaged and st.db_engaged is True
    finally:
        with connect(database_url) as conn, conn.transaction():
            disengage(conn, HUMAN, "end of drill")
    assert kill_switch_status(database_url, tmp_path).engaged is False

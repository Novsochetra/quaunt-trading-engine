"""Persistent kill switch / emergency stop, independent of any AI component.

State sources (fail closed - engaged wins):

1. File override ``<data_dir>/KILL_SWITCH``: while the file exists the switch is engaged, even if
   the database is unreachable. Only a human operator removes it (``rm``); nothing in code
   deletes it.
2. Table ``risk_kill_switch`` (append-only transitions): latest row is the state; no rows =
   never engaged.
3. Database unreachable / query error / no connection => engaged.

Engaging is always allowed (human, system or AI actor - it only makes the system safer).
Disengaging requires a human actor and a non-empty reason (enforced here and by a DB CHECK).
Every DB transition is written to ``audit_logs``.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import psycopg
from psycopg.rows import dict_row

from quantlab.common.contract_store import audit
from quantlab.common.timeutils import ensure_utc, system_clock, to_iso_z
from quantlab.contracts.generated.common_schema import Actor

KILL_SWITCH_FILENAME = "KILL_SWITCH"
CONNECT_TIMEOUT_SECONDS = 5
_LOCK_KEY = "quantlab.risk.kill_switch"

Source = Literal["file", "db", "db_error", "no_db", "default"]


class KillSwitchError(PermissionError):
    """A kill-switch transition is not allowed (e.g. non-human disengage, empty reason)."""


@dataclass(frozen=True)
class KillSwitchState:
    engaged: bool
    source: Source  # what determined ``engaged``
    file_present: bool
    db_engaged: bool | None  # None = unknown (DB error / no connection)
    reason: str | None
    actor: str | None  # "type:id" of the last DB transition
    changed_at: datetime | None
    error: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "engaged": self.engaged,
            "source": self.source,
            "file_present": self.file_present,
            "db_engaged": self.db_engaged,
            "reason": self.reason,
            "actor": self.actor,
            "changed_at": None if self.changed_at is None else to_iso_z(self.changed_at),
            "error": self.error,
        }


def kill_switch_file(data_dir: Path) -> Path:
    return data_dir / KILL_SWITCH_FILENAME


def file_engaged(data_dir: Path) -> bool:
    """True if the override file exists (or its presence cannot be determined)."""
    try:
        return kill_switch_file(data_dir).exists()
    except OSError:
        return True


def engage_file(data_dir: Path, actor: Actor, reason: str, now: datetime | None = None) -> Path:
    """Create the override file atomically (used when the DB is unavailable, or by operators)."""
    path = kill_switch_file(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    body = json.dumps(
        {
            "engaged": True,
            "reason": reason,
            "actor": f"{actor.type}:{actor.id}",
            "engaged_at": to_iso_z(now or system_clock()),
        }
    )
    fd, tmp = tempfile.mkstemp(dir=data_dir, prefix=".kill_switch.")
    with os.fdopen(fd, "w") as f:
        f.write(body + "\n")
    os.replace(tmp, path)
    return path


def read_kill_switch(conn: psycopg.Connection[Any] | None, data_dir: Path) -> KillSwitchState:
    """Current state. Never raises: any failure yields ``engaged=True``."""
    file_present = file_engaged(data_dir)
    if conn is None:
        return KillSwitchState(True, "no_db", file_present, None, None, None, None, "no database")
    try:
        with conn.transaction():  # savepoint: a failure does not poison the caller's transaction
            row = conn.execute(
                """SELECT engaged, reason, actor_type, actor_id, changed_at
                   FROM risk_kill_switch ORDER BY transition_id DESC LIMIT 1"""
            ).fetchone()
    except Exception as exc:  # fail closed on any DB problem
        return KillSwitchState(
            True, "db_error", file_present, None, None, None, None, f"{type(exc).__name__}: {exc}"
        )
    if row is None:
        db_engaged, reason, actor, changed = False, None, None, None
    else:
        db_engaged = bool(row["engaged"])
        reason = str(row["reason"])
        actor = f"{row['actor_type']}:{row['actor_id']}"
        changed = row["changed_at"]
    if file_present:
        source: Source = "file"
    else:
        source = "db" if row is not None else "default"
    return KillSwitchState(
        engaged=file_present or db_engaged,
        source=source,
        file_present=file_present,
        db_engaged=db_engaged,
        reason=reason,
        actor=actor,
        changed_at=changed,
    )


def _transition(
    conn: psycopg.Connection[Any],
    *,
    engaged: bool,
    actor: Actor,
    reason: str,
    now: datetime | None,
) -> None:
    if not reason or not reason.strip():
        raise KillSwitchError("a non-empty reason is required")
    at = ensure_utc(now) if now is not None else system_clock()
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (_LOCK_KEY,))
    previous = conn.execute(
        "SELECT engaged FROM risk_kill_switch ORDER BY transition_id DESC LIMIT 1"
    ).fetchone()
    row = conn.execute(
        """INSERT INTO risk_kill_switch (engaged, reason, actor_type, actor_id, changed_at)
           VALUES (%s, %s, %s, %s, %s) RETURNING transition_id""",
        (engaged, reason.strip(), actor.type, actor.id, at),
    ).fetchone()
    assert row is not None
    audit(
        conn,
        actor_type=actor.type,
        actor_id=actor.id,
        action="kill_switch.engage" if engaged else "kill_switch.disengage",
        subject_type="risk_kill_switch",
        subject_id=str(row["transition_id"]),
        details={
            "reason": reason.strip(),
            "previous_engaged": None if previous is None else bool(previous["engaged"]),
            "changed_at": to_iso_z(at),
        },
    )


def engage(
    conn: psycopg.Connection[Any], actor: Actor, reason: str, now: datetime | None = None
) -> None:
    """Engage the kill switch (always allowed, any actor). Commit is the caller's job."""
    _transition(conn, engaged=True, actor=actor, reason=reason, now=now)


def disengage(
    conn: psycopg.Connection[Any], actor: Actor, reason: str, now: datetime | None = None
) -> None:
    """Disengage (human actor + reason required). The file override is not touched."""
    if actor.type != "human":
        raise KillSwitchError(f"only a human may disengage the kill switch (got {actor.type})")
    _transition(conn, engaged=False, actor=actor, reason=reason, now=now)


def _connect(database_url: str) -> psycopg.Connection[dict[str, Any]]:
    conn: psycopg.Connection[dict[str, Any]] = psycopg.connect(
        database_url, row_factory=dict_row, connect_timeout=CONNECT_TIMEOUT_SECONDS
    )
    conn.execute("SET TIME ZONE 'UTC'")
    return conn


def kill_switch_status(database_url: str | None, data_dir: Path) -> KillSwitchState:
    """Read the state using a fresh short-timeout connection (DB failure => engaged)."""
    if database_url is None:
        return read_kill_switch(None, data_dir)
    try:
        conn = _connect(database_url)
    except Exception as exc:
        return KillSwitchState(
            True,
            "db_error",
            file_engaged(data_dir),
            None,
            None,
            None,
            None,
            f"{type(exc).__name__}: {exc}",
        )
    try:
        return read_kill_switch(conn, data_dir)
    finally:
        conn.close()


def engage_failsafe(
    database_url: str | None,
    data_dir: Path,
    actor: Actor,
    reason: str,
    now: datetime | None = None,
) -> Literal["db", "file"]:
    """Engage in the DB in its own committed transaction; if that fails, create the override
    file. Returns where the engagement was recorded. Raises only if both fail."""
    if not reason or not reason.strip():
        raise KillSwitchError("a non-empty reason is required")
    if database_url is not None:
        try:
            with _connect(database_url) as conn, conn.transaction():
                engage(conn, actor, reason, now)
            return "db"
        except Exception:  # fall back to the file override
            pass
    engage_file(data_dir, actor, reason, now)
    return "file"

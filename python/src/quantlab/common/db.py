"""PostgreSQL access and a minimal, checksummed SQL migration runner.

Migrations are plain SQL files in ``db/migrations`` named ``NNNN_description.sql`` and applied
in lexical order inside a transaction each. Applied migrations are recorded with their SHA-256;
editing an applied migration is detected and refused (add a new migration instead).

Number ranges are reserved per engine so parallel work does not collide:
0001-0099 foundation, 0100 engine01, 0200 engine02, 0300 engine03, 0400 engine04,
0500 engine05, 0600 engine06, 0700 engine07, 0800 ai, 0900 api/integration.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from quantlab.common.hashing import sha256_bytes
from quantlab.common.paths import migrations_dir

_MIGRATION_RE = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")


class MigrationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Migration:
    version: str
    name: str
    path: Path
    checksum: str


def connect(database_url: str, autocommit: bool = False) -> psycopg.Connection[dict[str, object]]:
    conn: psycopg.Connection[dict[str, object]] = psycopg.connect(
        database_url, row_factory=dict_row, autocommit=autocommit
    )
    with conn.cursor() as cur:
        cur.execute("SET TIME ZONE 'UTC'")
    if not autocommit:
        conn.commit()
    return conn


@contextmanager
def transaction(database_url: str) -> Iterator[psycopg.Connection[dict[str, object]]]:
    conn = connect(database_url)
    try:
        with conn.transaction():
            yield conn
    finally:
        conn.close()


def discover_migrations(directory: Path | None = None) -> list[Migration]:
    directory = directory or migrations_dir()
    out: list[Migration] = []
    for path in sorted(directory.glob("*.sql")):
        m = _MIGRATION_RE.match(path.name)
        if not m:
            raise MigrationError(f"invalid migration file name: {path.name}")
        out.append(Migration(m.group(1), path.name, path, sha256_bytes(path.read_bytes())))
    versions = [m.version for m in out]
    if len(set(versions)) != len(versions):
        raise MigrationError(f"duplicate migration version numbers: {versions}")
    return out


def migrate(database_url: str, directory: Path | None = None) -> list[str]:
    """Apply pending migrations. Returns names of newly applied migrations."""
    applied_now: list[str] = []
    with connect(database_url, autocommit=True) as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS schema_migrations (
                   version TEXT PRIMARY KEY,
                   name TEXT NOT NULL,
                   checksum TEXT NOT NULL,
                   applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"""
        )
        # Serialise concurrent migrators.
        conn.execute("SELECT pg_advisory_lock(727274)")
        try:
            rows = conn.execute("SELECT version, name, checksum FROM schema_migrations").fetchall()
            applied = {str(r["version"]): r for r in rows}
            for mig in discover_migrations(directory):
                if mig.version in applied:
                    if applied[mig.version]["checksum"] != mig.checksum:
                        raise MigrationError(
                            f"applied migration {mig.name} was modified; "
                            "add a new migration instead"
                        )
                    continue
                with conn.transaction():
                    conn.execute(mig.path.read_text().encode())
                    conn.execute(
                        "INSERT INTO schema_migrations (version, name, checksum) VALUES (%s, %s, %s)",
                        (mig.version, mig.name, mig.checksum),
                    )
                applied_now.append(mig.name)
        finally:
            conn.execute("SELECT pg_advisory_unlock(727274)")
    return applied_now

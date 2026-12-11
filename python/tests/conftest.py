"""Shared test fixtures.

Integration tests get an isolated, freshly migrated PostgreSQL database per test session
(``quantlab_t_<random>``), so concurrent test runs never interfere. The admin connection URL is
``QUANTLAB_TEST_DATABASE_URL`` (default: local quantlab role). Tests marked ``integration`` FAIL
(not skip) if PostgreSQL is unreachable, unless ``QUANTLAB_SKIP_DB_TESTS=1`` is set explicitly.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest

from quantlab.common.db import connect, migrate

ADMIN_URL = os.environ.get(
    "QUANTLAB_TEST_DATABASE_URL", "postgresql://quantlab:quantlab@localhost:5432/quantlab_test"
)


def _with_db(url: str, dbname: str) -> str:
    base, _, _ = url.rpartition("/")
    return f"{base}/{dbname}"


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    if os.environ.get("QUANTLAB_SKIP_DB_TESTS") == "1":
        pytest.skip("QUANTLAB_SKIP_DB_TESTS=1 set explicitly")
    name = f"quantlab_t_{secrets.token_hex(6)}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    url = _with_db(ADMIN_URL, name)
    try:
        migrate(url)
        yield url
    finally:
        with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture
def db(database_url: str) -> Iterator[psycopg.Connection[Any]]:
    """Connection whose work is rolled back after each test."""
    conn = connect(database_url)
    try:
        yield conn
    finally:
        conn.rollback()
        conn.close()

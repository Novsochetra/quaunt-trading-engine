"""Fixtures for the cross-engine end-to-end tests.

The execution engine and the paper venue COMMIT on their own connections (as in production), so
the end-to-end flow runs against its own freshly created and migrated temporary database - the
same mechanism as the shared ``database_url`` fixture (same admin URL, ``quantlab_e2e_<hex>``
instead of ``quantlab_t_<hex>``), dropped afterwards - never the dev DB. Using the shared
session database would leak committed rows into other packages' tests that count rows.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Iterator

import psycopg
import pytest

from quantlab.common.db import migrate

ADMIN_URL = os.environ.get(
    "QUANTLAB_TEST_DATABASE_URL", "postgresql://quantlab:quantlab@localhost:5432/quantlab_test"
)


@pytest.fixture(scope="session")
def e2e_db_url() -> Iterator[str]:
    if os.environ.get("QUANTLAB_SKIP_DB_TESTS") == "1":
        pytest.skip("QUANTLAB_SKIP_DB_TESTS=1 set explicitly")
    name = f"quantlab_e2e_{secrets.token_hex(6)}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    base, _, _ = ADMIN_URL.rpartition("/")
    url = f"{base}/{name}"
    try:
        migrate(url)
        yield url
    finally:
        with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')

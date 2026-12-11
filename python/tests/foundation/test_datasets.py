from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import polars as pl
import psycopg
import pytest

from quantlab.common.datasets import DatasetIntegrityError, DatasetStore

pytestmark = pytest.mark.integration


def frame(n: int = 3) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "open_time": [datetime(2024, 1, 1, h, tzinfo=UTC) for h in range(n)][::-1],
            "close": [float(i) for i in range(n)],
        }
    )


def write(store: DatasetStore, db: psycopg.Connection[Any], df: pl.DataFrame):  # type: ignore[no-untyped-def]
    return store.write(
        db,
        dataset_id="test.ds",
        dataset_kind="candles",
        layer="raw",
        frame=df,
        schema_version="1",
        sort_by=["open_time"],
        time_column="open_time",
        instrument_id="binance:spot:BTCUSDT",
        timeframe="1h",
    )


def test_write_is_idempotent_and_versioned(db: psycopg.Connection[Any], tmp_path: Path) -> None:
    store = DatasetStore(tmp_path)
    a = write(store, db, frame(3))
    assert a.dataset_version == 1 and a.row_count == 3
    assert a.time_start == datetime(2024, 1, 1, 0, tzinfo=UTC)
    assert write(store, db, frame(3)) == a  # same content -> same version
    b = write(store, db, frame(4))
    assert b.dataset_version == 2
    assert store.get(db, "test.ds") == b
    assert store.get(db, "test.ds", 1) == a
    out = store.read(a.ref())
    assert out["open_time"].is_sorted()


def test_tampering_detected(db: psycopg.Connection[Any], tmp_path: Path) -> None:
    store = DatasetStore(tmp_path)
    a = write(store, db, frame(3))
    p = store.path_for(a.uri)
    p.chmod(0o644)
    p.write_bytes(p.read_bytes() + b"x")
    with pytest.raises(DatasetIntegrityError):
        store.read(a)


def test_uri_cannot_escape(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        DatasetStore(tmp_path).path_for("../../etc/passwd")

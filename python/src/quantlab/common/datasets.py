"""Immutable, content-addressed Parquet dataset store with a PostgreSQL registry.

* A dataset (``dataset_id``) is a logical series, e.g. ``candles.binance.spot.BTCUSDT.1h``.
* Each write creates a new immutable *version* (1, 2, ...) unless the exact same content
  already exists for that dataset, in which case the existing version is returned (idempotent).
* Files are written once, made read-only and verified by SHA-256 on read.
* URIs are relative to the data directory so the data directory can be relocated.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import polars as pl
import psycopg
from psycopg.types.json import Jsonb

from quantlab.common.hashing import sha256_file


class DatasetIntegrityError(RuntimeError):
    """Stored file does not match its registered content hash."""


@dataclass(frozen=True)
class StoredDataset:
    dataset_id: str
    dataset_version: int
    content_hash: str
    uri: str
    row_count: int
    dataset_kind: str
    layer: str
    time_start: datetime | None
    time_end: datetime | None

    def ref(self) -> dict[str, Any]:
        """``DatasetRef`` contract payload."""
        return {
            "dataset_id": self.dataset_id,
            "dataset_version": self.dataset_version,
            "content_hash": self.content_hash,
            "uri": self.uri,
        }


_COLUMNS = (
    "dataset_id, dataset_version, content_hash, uri, row_count, dataset_kind, layer, "
    "time_start, time_end"
)


def _row_to_stored(row: dict[str, Any]) -> StoredDataset:
    return StoredDataset(**{k: row[k] for k in StoredDataset.__dataclass_fields__})


class DatasetStore:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir

    def path_for(self, uri: str) -> Path:
        path = (self.data_dir / uri).resolve()
        if not path.is_relative_to(self.data_dir.resolve()):
            raise ValueError(f"dataset uri escapes data dir: {uri}")
        return path

    def write(
        self,
        conn: psycopg.Connection[Any],
        *,
        dataset_id: str,
        dataset_kind: str,
        layer: str,
        frame: pl.DataFrame,
        schema_version: str,
        sort_by: list[str],
        time_column: str | None = None,
        instrument_id: str | None = None,
        timeframe: str | None = None,
        source_id: str | None = None,
        parent_refs: list[dict[str, Any]] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> StoredDataset:
        """Write ``frame`` as a new immutable version (or return the identical existing one)."""
        if layer not in {"raw", "normalized", "derived"}:
            raise ValueError(f"invalid layer {layer}")
        frame = frame.sort(sort_by, maintain_order=True)
        time_start: datetime | None = None
        time_end: datetime | None = None
        if time_column is not None and frame.height:
            time_start = cast(datetime, frame[time_column].min())
            time_end = cast(datetime, frame[time_column].max())
        tmp_dir = self.data_dir / ".tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=tmp_dir, suffix=".parquet")
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            frame.write_parquet(tmp_path, compression="zstd", compression_level=3, statistics=True)
            digest = sha256_file(tmp_path)
            # Serialise version allocation per dataset id.
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (dataset_id,))
            existing = conn.execute(
                f"SELECT {_COLUMNS} FROM dataset_versions WHERE dataset_id=%s AND content_hash=%s",
                (dataset_id, digest),
            ).fetchone()
            if existing is not None:
                return _row_to_stored(existing)
            row = conn.execute(
                "SELECT COALESCE(MAX(dataset_version), 0) + 1 AS v FROM dataset_versions "
                "WHERE dataset_id=%s",
                (dataset_id,),
            ).fetchone()
            assert row is not None
            version = int(row["v"])
            uri = f"{layer}/{dataset_id}/v{version:05d}/data-{digest[:16]}.parquet"
            final = self.path_for(uri)
            final.parent.mkdir(parents=True, exist_ok=True)
            if final.exists():  # leftover from a rolled-back transaction with same content
                if sha256_file(final) != digest:
                    raise DatasetIntegrityError(f"unexpected existing file {final}")
                tmp_path.unlink()
            else:
                os.replace(tmp_path, final)
            final.chmod(0o444)
            conn.execute(
                """INSERT INTO dataset_versions (dataset_id, dataset_version, dataset_kind, layer,
                       instrument_id, timeframe, time_start, time_end, row_count, uri,
                       content_hash, schema_version, source_id, parent_refs, metadata)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    dataset_id,
                    version,
                    dataset_kind,
                    layer,
                    instrument_id,
                    timeframe,
                    time_start,
                    time_end,
                    frame.height,
                    uri,
                    digest,
                    schema_version,
                    source_id,
                    Jsonb(parent_refs or []),
                    Jsonb(metadata or {}),
                ),
            )
            return StoredDataset(
                dataset_id,
                version,
                digest,
                uri,
                frame.height,
                dataset_kind,
                layer,
                time_start,
                time_end,
            )
        finally:
            if tmp_path.exists():
                tmp_path.unlink()

    def get(
        self, conn: psycopg.Connection[Any], dataset_id: str, version: int | None = None
    ) -> StoredDataset | None:
        if version is None:
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM dataset_versions WHERE dataset_id=%s "
                "ORDER BY dataset_version DESC LIMIT 1",
                (dataset_id,),
            ).fetchone()
        else:
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM dataset_versions WHERE dataset_id=%s AND dataset_version=%s",
                (dataset_id, version),
            ).fetchone()
        return None if row is None else _row_to_stored(row)

    def read(self, ref: StoredDataset | dict[str, Any], verify: bool = True) -> pl.DataFrame:
        """Read a dataset version, verifying its SHA-256 (``DatasetRef`` dict or StoredDataset)."""
        uri = ref.uri if isinstance(ref, StoredDataset) else ref["uri"]
        expected = ref.content_hash if isinstance(ref, StoredDataset) else ref["content_hash"]
        path = self.path_for(uri)
        if verify and sha256_file(path) != expected:
            raise DatasetIntegrityError(f"content hash mismatch for {uri}")
        return pl.read_parquet(path)

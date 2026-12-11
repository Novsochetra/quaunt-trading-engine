"""Versioned time-series datasets on top of :class:`~quantlab.common.datasets.DatasetStore`.

Every logical series (e.g. ``candles.binance.spot.BTCUSDT.1h``) is stored as complete,
immutable versions. Ingestion merges incoming rows into the latest version with
*first-write-wins* semantics: rows with new keys are appended, existing rows are never
modified (a differing incoming row is counted as a conflict and reported). When nothing new
arrives no version is written, and identical content always maps to the same version
(content hash), so re-ingestion is idempotent.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import polars as pl
import psycopg

from quantlab.common import contract_store
from quantlab.common.datasets import DatasetStore, StoredDataset
from quantlab.common.hashing import deterministic_id
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import to_iso_z
from quantlab.contracts import from_payload
from quantlab.contracts.generated.market_data_reference_schema import MarketDataReference
from quantlab.market.candles import merge_series
from quantlab.market.instruments import PRODUCER_VERSION, Instrument


@dataclass(frozen=True)
class SeriesWrite:
    stored: StoredDataset | None
    previous: StoredDataset | None
    added_rows: int
    conflicts: int
    conflict_examples: list[str]

    @property
    def new_version(self) -> bool:
        return self.stored is not None and (
            self.previous is None or self.stored.dataset_version != self.previous.dataset_version
        )


def latest_frame(
    conn: psycopg.Connection[Any], store: DatasetStore, dataset_id: str
) -> tuple[StoredDataset | None, pl.DataFrame | None]:
    ref = store.get(conn, dataset_id)
    if ref is None:
        return None, None
    return ref, store.read(ref)


def append_series(
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    *,
    dataset_id: str,
    dataset_kind: str,
    layer: str,
    incoming: pl.DataFrame,
    key: str | list[str],
    value_columns: tuple[str, ...] | list[str],
    schema_version: str,
    time_column: str,
    instrument: Instrument,
    timeframe: str | None,
    source_id: str | None,
    parent_refs: list[dict[str, Any]] | None = None,
    metadata: dict[str, Any] | None = None,
) -> SeriesWrite:
    """Merge ``incoming`` into the latest version of ``dataset_id`` (new version if changed)."""
    previous, existing = latest_frame(conn, store, dataset_id)
    merged = merge_series(existing, incoming, key, value_columns)
    if merged.added == 0:
        return SeriesWrite(previous, previous, 0, merged.conflicts, merged.conflict_examples)
    keys = [key] if isinstance(key, str) else key
    stored = store.write(
        conn,
        dataset_id=dataset_id,
        dataset_kind=dataset_kind,
        layer=layer,
        frame=merged.frame,
        schema_version=schema_version,
        sort_by=keys,
        time_column=time_column,
        instrument_id=instrument.instrument_id,
        timeframe=timeframe,
        source_id=source_id,
        parent_refs=parent_refs,
        metadata=metadata,
    )
    return SeriesWrite(stored, previous, merged.added, merged.conflicts, merged.conflict_examples)


def write_frame(
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    *,
    dataset_id: str,
    dataset_kind: str,
    layer: str,
    frame: pl.DataFrame,
    sort_by: list[str],
    schema_version: str,
    time_column: str,
    instrument: Instrument,
    timeframe: str | None,
    source_id: str | None,
    parent_refs: list[dict[str, Any]] | None = None,
    metadata: dict[str, Any] | None = None,
) -> SeriesWrite:
    """Write a complete frame (derived datasets recomputed from their parents)."""
    previous = store.get(conn, dataset_id)
    stored = store.write(
        conn,
        dataset_id=dataset_id,
        dataset_kind=dataset_kind,
        layer=layer,
        frame=frame,
        schema_version=schema_version,
        sort_by=sort_by,
        time_column=time_column,
        instrument_id=instrument.instrument_id,
        timeframe=timeframe,
        source_id=source_id,
        parent_refs=parent_refs,
        metadata=metadata,
    )
    added = frame.height if previous is None else max(frame.height - previous.row_count, 0)
    return SeriesWrite(stored, previous, added, 0, [])


def reference_id_for(stored: StoredDataset) -> str:
    return deterministic_id("mdr", stored.dataset_id, stored.dataset_version)


def publish_reference(
    conn: psycopg.Connection[Any],
    stored: StoredDataset,
    *,
    kind: str,
    instrument: Instrument,
    timeframe: str | None,
    time_end_exclusive: datetime | None = None,
    quality_report_id: str | None = None,
    sources: list[dict[str, Any]] | None = None,
    producer: str = "engine01.market",
) -> str:
    """Publish the ``MarketDataReference`` for a dataset version (once per version)."""
    ref_id = reference_id_for(stored)
    if contract_store.get(conn, MarketDataReference, ref_id) is not None:
        return ref_id
    if stored.time_start is None or stored.time_end is None:
        raise ValueError(f"dataset {stored.dataset_id} v{stored.dataset_version} is empty")
    end = time_end_exclusive or (stored.time_end + timedelta(milliseconds=1))
    payload = {
        "schema_version": "1.0.0",
        "reference_id": ref_id,
        "dataset": stored.ref(),
        "dataset_kind": kind,
        "layer": stored.layer,
        "instrument": instrument.ref(),
        "timeframe": timeframe,
        "time_range": {"start": to_iso_z(stored.time_start), "end": to_iso_z(end)},
        "row_count": stored.row_count,
        "quality_report_id": quality_report_id,
        "provenance": provenance(producer, PRODUCER_VERSION, sources=sources or []),
    }
    contract_store.publish(conn, from_payload(MarketDataReference, payload))
    return ref_id

"""``MarketSnapshot`` publisher: measured state as of the last *closed* candle."""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

import polars as pl
import psycopg

from quantlab.common import contract_store
from quantlab.common.datasets import DatasetStore, StoredDataset
from quantlab.common.hashing import deterministic_id
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import ensure_utc, interval_delta, system_clock, to_iso_z
from quantlab.contracts import from_payload
from quantlab.contracts.generated.market_snapshot_schema import MarketSnapshot
from quantlab.market.collector import ARCHIVE_STALE_AFTER
from quantlab.market.derivatives import decimal_str
from quantlab.market.features import BOOK_FEATURES, CANDLE_FEATURES, FeatureSpec
from quantlab.market.instruments import PRODUCER_VERSION, Instrument
from quantlab.market.metrics import compute_metrics
from quantlab.market.quality import assess_candles, persist_report
from quantlab.market.series import publish_reference, write_frame

METRICS_SCHEMA_VERSION = "market_metrics/1"
_QUALITY_TO_STATUS = {"pass": "ok", "warn": "degraded", "fail": "failed"}
MAX_LOOKBACK = max(f.lookback_bars or 0 for f in CANDLE_FEATURES)


def persist_metrics(
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    *,
    instrument: Instrument,
    timeframe: str,
    candles_ref: StoredDataset,
    metrics: pl.DataFrame,
) -> StoredDataset:
    """Write the derived metrics dataset (idempotent by content) and its reference."""
    w = write_frame(
        conn,
        store,
        dataset_id=instrument.dataset_id("market_metrics", timeframe),
        dataset_kind="market_metrics",
        layer="derived",
        frame=metrics,
        sort_by=["open_time"],
        schema_version=METRICS_SCHEMA_VERSION,
        time_column="open_time",
        instrument=instrument,
        timeframe=timeframe,
        source_id=None,
        parent_refs=[candles_ref.ref()],
        metadata={"features": [f.ref for f in CANDLE_FEATURES]},
    )
    assert w.stored is not None
    publish_reference(
        conn,
        w.stored,
        kind="market_metrics",
        instrument=instrument,
        timeframe=timeframe,
        time_end_exclusive=metrics["close_time"].max(),  # type: ignore[arg-type]
        sources=[
            {
                "kind": "dataset",
                "ref": f"{candles_ref.dataset_id}@{candles_ref.dataset_version}",
                "content_hash": candles_ref.content_hash,
            }
        ],
        producer="engine01.market.metrics",
    )
    return w.stored


def _metric_value(spec: FeatureSpec, value: Any, observed_at: datetime) -> dict[str, Any]:
    ok = value is not None and math.isfinite(float(value))
    return {
        "name": spec.name,
        "value": float(value) if ok else None,
        "unit": spec.unit,
        "status": "derived" if ok else "unavailable",
        "feature_ref": spec.ref,
        "observed_at": to_iso_z(observed_at),
    }


def publish_market_snapshot(
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    instrument: Instrument,
    timeframe: str,
    *,
    now: datetime | None = None,
    book: dict[str, float | None] | None = None,
    book_observed_at: datetime | None = None,
) -> MarketSnapshot:
    """Publish the snapshot for the latest closed candle (idempotent per candle + version)."""
    now = ensure_utc(now or system_clock())
    ref = store.get(conn, instrument.dataset_id("candles", timeframe))
    if ref is None:
        raise ValueError(f"no candles for {instrument.instrument_id} {timeframe}; ingest first")
    candles = store.read(ref).filter(pl.col("close_time") <= now)
    if candles.height == 0:
        raise ValueError("no closed candles")
    last = candles.row(-1, named=True)
    snapshot_id = deterministic_id(
        "msnap",
        instrument.instrument_id,
        timeframe,
        to_iso_z(last["open_time"]),
        ref.dataset_version,
    )
    existing = contract_store.get(conn, MarketSnapshot, snapshot_id)
    if existing is not None:
        return existing
    as_of: datetime = last["close_time"]
    metrics = compute_metrics(candles, timeframe)
    metrics_ref = persist_metrics(
        conn, store, instrument=instrument, timeframe=timeframe, candles_ref=ref, metrics=metrics
    )
    row = metrics.row(-1, named=True)
    values = [_metric_value(f, row[f.name], as_of) for f in CANDLE_FEATURES]
    for f in BOOK_FEATURES:
        if f.name == "book_depth_imbalance_1pct":
            continue
        v = (book or {}).get(f.name)
        values.append(_metric_value(f, v, book_observed_at or as_of))
    step = interval_delta(timeframe)
    first_open: datetime = candles["open_time"].min()  # type: ignore[assignment]
    q_start = as_of - step * (MAX_LOOKBACK + 1)
    stale_after = 2 * step if instrument.market_type == "spot" else ARCHIVE_STALE_AFTER + step
    report = assess_candles(
        candles,
        instrument=instrument,
        timeframe=timeframe,
        start=max(q_start, first_open),
        end=as_of,
        now=now,
        stale_after=stale_after,
        dataset=ref,
    )
    report_id = persist_report(conn, report, instrument=instrument)
    payload = {
        "schema_version": "1.0.0",
        "snapshot_id": snapshot_id,
        "instrument": instrument.ref(),
        "timeframe": timeframe,
        "as_of": to_iso_z(as_of),
        "last_candle_open_time": to_iso_z(last["open_time"]),
        "close_price": decimal_str(last["close"]),
        "metrics": values,
        "data_quality_status": _QUALITY_TO_STATUS[report.status],
        "quality_report_id": report_id,
        "source_datasets": [ref.ref(), metrics_ref.ref()],
        "provenance": provenance(
            "engine01.market.snapshot",
            PRODUCER_VERSION,
            sources=[
                {
                    "kind": "dataset",
                    "ref": f"{ref.dataset_id}@{ref.dataset_version}",
                    "content_hash": ref.content_hash,
                }
            ],
            notes=f"quality window: last {MAX_LOOKBACK + 1} bars (max feature lookback)",
        ),
    }
    snap = from_payload(MarketSnapshot, payload)
    contract_store.publish(conn, snap)
    return snap

"""Order book collection: REST depth snapshots and the USD-M ``bookDepth`` archive."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import polars as pl

from quantlab.common import contract_store
from quantlab.common.datasets import StoredDataset
from quantlab.common.timeutils import ensure_utc
from quantlab.contracts.generated.order_book_snapshot_schema import OrderBookSnapshot
from quantlab.market.adapters.archive import ArchiveFile
from quantlab.market.candles import UTC_US
from quantlab.market.collector import ErrorScope, FetchReport, MarketContext, read_tables
from quantlab.market.instruments import SOURCE_ARCHIVE, Instrument
from quantlab.market.jobs import JobRecorder
from quantlab.market.orderbook import (
    BOOK_DEPTH_SCHEMA_VERSION,
    DepthSnapshot,
    book_metrics,
    normalize_book_depth,
    snapshot_contract,
)
from quantlab.market.parsing import BOOK_DEPTH_COLUMNS
from quantlab.market.quality import Check, assess_series, persist_report
from quantlab.market.series import publish_reference, write_frame

BOOK_DEPTH_STEP = timedelta(seconds=30)  # observed publication cadence (~30 s)


@dataclass(frozen=True)
class BookCapture:
    snapshot: OrderBookSnapshot
    metrics: dict[str, float | None]
    receive_time: datetime


def capture_book_snapshot(
    ctx: MarketContext,
    instrument: Instrument,
    *,
    limit: int = 100,
    sampling_interval_ms: int | None = None,
    publish: bool = True,
) -> BookCapture:
    """Fetch a REST depth snapshot, compute book metrics and publish ``OrderBookSnapshot``.

    A standalone REST snapshot is internally consistent (``sequence_status='in_sync'``).
    """
    rest = ctx.rest_for(instrument)
    if rest is None:
        raise RuntimeError(
            f"no REST adapter configured for {instrument.market_type} "
            "(USD-M REST needs QUANTLAB_BINANCE_FAPI_BASE_URL; geo-blocked here)"
        )
    payload = rest.depth(instrument.symbol, limit)
    received = ctx.clock()
    snap = DepthSnapshot.from_rest(payload, received)
    contract = snapshot_contract(
        instrument=instrument,
        bids=snap.bids,
        asks=snap.asks,
        last_update_id=snap.last_update_id,
        receive_time=received,
        exchange_time=snap.exchange_time,
        depth_limit=limit,
        sequence_status="in_sync",
        sampling_interval_ms=sampling_interval_ms,
        source=f"{rest.http.base_url}{rest._prefix}/depth?symbol={instrument.symbol}&limit={limit}",
    )
    if publish:
        contract_store.publish(ctx.conn, contract)
    return BookCapture(contract, book_metrics(snap.bids, snap.asks), received)


@dataclass(frozen=True)
class BookDepthIngestResult:
    job_id: str
    days_ingested: list[str]
    days_unavailable: list[str]
    datasets: list[StoredDataset]
    quality_report_id: str
    quality_status: str


def ingest_book_depth(
    ctx: MarketContext,
    instrument: Instrument,
    start: datetime,
    end: datetime,
    *,
    force: bool = False,
) -> BookDepthIngestResult:
    """Ingest USD-M ``bookDepth`` daily archives into per-day normalized datasets."""
    if instrument.market_type != "usdm_perp":
        raise ValueError("bookDepth archive exists only for USD-M futures")
    conn, store = ctx.conn, ctx.store
    now = ctx.clock()
    s, e = ensure_utc(start), ensure_utc(end)
    job = JobRecorder(
        conn,
        job_type="market.ingest_book_depth",
        source_id=SOURCE_ARCHIVE,
        instrument_id=instrument.instrument_id,
        params={"start": s.isoformat(), "end": e.isoformat(), "force": force},
        clock=ctx.clock,
    )
    scope = ErrorScope(ctx)
    days: list[date] = []
    d = s.date()
    while d < now.date() and datetime(d.year, d.month, d.day, tzinfo=s.tzinfo) < e:
        days.append(d)
        d += timedelta(days=1)
    done: list[str] = []
    unavailable: list[str] = []
    datasets: list[StoredDataset] = []
    malformed = 0
    frames: list[pl.DataFrame] = []
    for day in days:
        ds_id = instrument.dataset_id("book_depth", day.isoformat())
        existing = store.get(conn, ds_id)
        if existing is not None and not force:
            datasets.append(existing)
            frames.append(store.read(existing))
            continue
        fetched = ctx.archive.fetch(
            ArchiveFile(instrument.market_type, "bookDepth", "daily", instrument.symbol, day)
        )
        if not fetched.ok:
            unavailable.append(f"{day}: {fetched.status}")
            continue
        tables = read_tables(ctx.archive, FetchReport(fetched=[fetched]), BOOK_DEPTH_COLUMNS)
        if not tables:
            unavailable.append(f"{day}: unreadable")
            continue
        frame, bad = normalize_book_depth(tables[0][1].frame)
        malformed += bad
        w = write_frame(
            conn,
            store,
            dataset_id=ds_id,
            dataset_kind="book_depth",
            layer="normalized",
            frame=frame,
            sort_by=["observed_at", "percentage"],
            schema_version=BOOK_DEPTH_SCHEMA_VERSION,
            time_column="observed_at",
            instrument=instrument,
            timeframe=None,
            source_id=SOURCE_ARCHIVE,
            metadata={"archive_url": fetched.url, "archive_sha256": fetched.sha256},
        )
        assert w.stored is not None
        publish_reference(
            conn,
            w.stored,
            kind="book_depth",
            instrument=instrument,
            timeframe=None,
            sources=[{"kind": "url", "ref": fetched.url, "content_hash": fetched.sha256}],
            producer="engine01.market.orderbook",
        )
        datasets.append(w.stored)
        frames.append(frame)
        done.append(day.isoformat())
    combined = (
        pl.concat(frames).select("observed_at").unique()
        if frames
        else pl.DataFrame(schema={"observed_at": UTC_US})
    )
    errors = scope.errors()
    report = assess_series(
        combined.sort("observed_at"),
        instrument=instrument,
        dataset_kind="book_depth",
        time_column="observed_at",
        key=["observed_at"],
        start=s,
        end=min(e, datetime(now.year, now.month, now.day, tzinfo=s.tzinfo)),
        now=now,
        step=None,
        api_errors=errors,
        extra_checks=[
            Check(
                "malformed_rows",
                "warn" if malformed else "pass",
                malformed,
                "bookDepth rows rejected",
            ),
            Check(
                "archive_days_unavailable",
                "warn" if unavailable else "pass",
                len(unavailable),
                "daily bookDepth files not published / failed",
                unavailable[:10],
            ),
        ],
    )
    report_id = persist_report(conn, report, instrument=instrument, job_id=job.job_id)
    job.record_api_errors(errors)
    result: dict[str, Any] = {
        "days": done,
        "unavailable": unavailable,
        "quality_report_id": report_id,
    }
    job.finish("succeeded", rows_ingested=sum(x.row_count for x in datasets), result=result)
    return BookDepthIngestResult(job.job_id, done, unavailable, datasets, report_id, report.status)

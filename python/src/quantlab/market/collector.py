"""Candle collector: archive-first, REST-for-recent ingestion with gap backfill.

Flow for ``ingest_candles(ctx, instrument, timeframe, start, end)``:

1. ``end`` is capped at the open time of the current (unclosed) candle - closed candles only.
2. Missing open times in ``[start, end)`` are computed against the latest normalized version
   (all of them with ``force=True``). Nothing missing -> nothing fetched.
3. Missing days are fetched from ``data.binance.vision``: monthly zips for completed months,
   daily zips otherwise (and as fallback when a monthly zip is not yet published). Each zip is
   verified against its ``.CHECKSUM`` and cached (raw archive layer).
4. Spot only: still-missing intervals (typically today and yesterday, not yet archived) are
   fetched from ``data-api.binance.vision`` REST; the unclosed candle is discarded.
   USD-M REST is used only when ``QUANTLAB_BINANCE_FAPI_BASE_URL`` is configured.
5. Raw rows (exact strings, incl. rejected ones) -> ``raw_klines.*`` (raw layer); validated
   rows -> ``candles.*`` (normalized layer); both merged first-write-wins (idempotent).
6. Native coarse candles are compared with candles resampled from the 1h dataset.
7. A ``DataQualityReport`` and ``MarketDataReference`` records are persisted; the
   ``ingestion_jobs`` row records parameters, counts and outcome.

Gaps that the sources cannot fill stay missing and are reported - never interpolated.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import polars as pl
import psycopg

from quantlab.common.datasets import DatasetStore, StoredDataset
from quantlab.common.log import get_logger, log_event
from quantlab.common.timeutils import (
    Clock,
    ensure_utc,
    floor_time,
    interval_delta,
    interval_ms,
    system_clock,
    to_ms,
)
from quantlab.market.adapters.archive import ArchiveFile, BinanceArchiveClient, FetchedArchive
from quantlab.market.adapters.http import ApiError, HttpClient
from quantlab.market.adapters.rest import BinanceFuturesRest, BinanceSpotRest, _BinanceRest
from quantlab.market.candles import (
    CANDLE_SCHEMA_VERSION,
    CANDLE_VALUE_COLUMNS,
    RAW_KLINE_SCHEMA,
    RAW_KLINE_SCHEMA_VERSION,
    BatchStats,
    compare_candles,
    dedupe_first,
    empty_candles,
    expected_grid,
    find_gaps,
    normalize_klines,
    resample_candles,
)
from quantlab.market.instruments import (
    SOURCE_ARCHIVE,
    Instrument,
    check_timeframe,
)
from quantlab.market.jobs import JobRecorder
from quantlab.market.parsing import KLINE_COLUMNS, RawTable, json_rows_to_raw, read_raw_csv
from quantlab.market.quality import assess_candles, persist_report
from quantlab.market.series import SeriesWrite, append_series, latest_frame, publish_reference

log = get_logger(__name__)

# How long after a period ends its archive file is normally published (observed ~1 day).
ARCHIVE_STALE_AFTER = timedelta(days=2)


def publication_horizon(now: datetime, *, monthly_only: bool = False) -> datetime:
    """Latest time up to which archive data can be expected to be published.

    Daily archive files appear after the day ends (~next day); monthly-only datasets
    (``fundingRate``) after the month ends. Quality checks of archive-only series assess
    completeness up to this horizon; the lag beyond it is covered by the ``stale_feed`` check.
    """
    day = datetime(now.year, now.month, now.day, tzinfo=UTC)
    return day.replace(day=1) if monthly_only else day


@dataclass
class MarketContext:
    """Runtime dependencies of the collectors (injectable for tests)."""

    conn: psycopg.Connection[Any]
    store: DatasetStore
    archive: BinanceArchiveClient
    spot_rest: BinanceSpotRest | None = None
    futures_rest: BinanceFuturesRest | None = None
    clock: Clock = system_clock

    def rest_for(self, instrument: Instrument) -> _BinanceRest | None:
        return self.spot_rest if instrument.market_type == "spot" else self.futures_rest

    def http_clients(self) -> list[HttpClient]:
        out = [self.archive.http]
        out += [r.http for r in (self.spot_rest, self.futures_rest) if r is not None]
        return out


class ErrorScope:
    """Collects adapter errors raised after construction (per ingestion job)."""

    def __init__(self, ctx: MarketContext) -> None:
        self._marks = [(c, len(c.errors)) for c in ctx.http_clients()]

    def errors(self) -> list[ApiError]:
        return [e for c, n in self._marks for e in c.errors[n:]]


def month_start(d: date) -> date:
    return d.replace(day=1)


def next_month(d: date) -> date:
    return date(d.year + d.month // 12, d.month % 12 + 1, 1)


def days_of(times: Iterable[datetime]) -> list[date]:
    return sorted({ensure_utc(t).date() for t in times})


@dataclass
class FetchReport:
    fetched: list[FetchedArchive] = field(default_factory=list)
    not_found: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    daily_tried: set[date] = field(default_factory=set)
    daily_fallback_days: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "files_ok": len(self.fetched),
            "files_from_cache": sum(1 for f in self.fetched if f.from_cache),
            "files_not_found": self.not_found[:50],
            "files_failed": self.failed[:50],
            "daily_fallback_days": self.daily_fallback_days[:50],
        }

    def add(self, res: FetchedArchive) -> None:
        if res.spec.period == "daily":
            self.daily_tried.add(res.spec.day)
        if res.ok:
            self.fetched.append(res)
        elif res.status == "not_found":
            self.not_found.append(res.url)
        else:
            self.failed.append(f"{res.url}: {res.status} {res.error}")


def fetch_archive_days(
    archive: BinanceArchiveClient,
    *,
    instrument: Instrument,
    data_type: str,
    interval: str | None,
    days: Sequence[date],
    today: date,
    monthly: bool = True,
    daily: bool = True,
    refresh: bool = False,
) -> FetchReport:
    """Fetch the archive files covering ``days`` (monthly for completed months, else daily)."""
    report = FetchReport()
    by_month: dict[date, list[date]] = {}
    for d in days:
        by_month.setdefault(month_start(d), []).append(d)

    def spec(period: str, d: date) -> ArchiveFile:
        return ArchiveFile(
            instrument.market_type,
            data_type,
            "monthly" if period == "monthly" else "daily",
            instrument.symbol,
            d,
            interval,
        )

    monthly_specs = [
        spec("monthly", m) for m in sorted(by_month) if monthly and next_month(m) <= today
    ]
    daily_days: list[date] = []
    for m, ds in sorted(by_month.items()):
        if not (monthly and next_month(m) <= today):
            daily_days += [d for d in ds if d < today]
    for res in archive.fetch_many(monthly_specs, refresh=refresh):
        report.add(res)
        if res.status == "not_found":
            daily_days += [d for d in by_month[res.spec.day] if d < today]
    if daily:
        fetch_daily(
            archive,
            report,
            instrument=instrument,
            data_type=data_type,
            interval=interval,
            days=daily_days,
            refresh=refresh,
        )
    return report


def fetch_daily(
    archive: BinanceArchiveClient,
    report: FetchReport,
    *,
    instrument: Instrument,
    data_type: str,
    interval: str | None,
    days: Iterable[date],
    refresh: bool = False,
) -> list[date]:
    """Fetch daily files for ``days`` not yet tried as daily files; results go to ``report``."""
    todo = sorted(set(days) - report.daily_tried)
    specs = [
        ArchiveFile(instrument.market_type, data_type, "daily", instrument.symbol, d, interval)
        for d in todo
    ]
    for res in archive.fetch_many(specs, refresh=refresh):
        report.add(res)
    return todo


def file_retrieved_at(fetched: FetchedArchive) -> datetime:
    assert fetched.local_path is not None
    return datetime.fromtimestamp(int(fetched.local_path.stat().st_mtime), UTC)


def read_tables(
    archive: BinanceArchiveClient,
    report: FetchReport,
    columns: Sequence[str],
    files: Sequence[FetchedArchive] | None = None,
) -> list[tuple[FetchedArchive, RawTable]]:
    out: list[tuple[FetchedArchive, RawTable]] = []
    for f in report.fetched if files is None else files:
        try:
            out.append((f, read_raw_csv(archive.read_csv_bytes(f), columns)))
        except (ValueError, OSError) as exc:  # corrupt zip despite checksum, bad CSV
            report.failed.append(f"{f.url}: unreadable ({exc})")
    return out


@dataclass(frozen=True)
class CandleIngestResult:
    job_id: str
    instrument_id: str
    timeframe: str
    start: datetime
    end: datetime
    status: str
    normalized: StoredDataset | None
    raw: StoredDataset | None
    new_version: bool
    rows_added: int
    missing_before: int
    missing_after: int
    quality_report_id: str
    quality_status: str
    reference_ids: list[str]
    details: dict[str, Any]


def _missing_times(
    existing: pl.DataFrame | None, start: datetime, end: datetime, interval: str
) -> list[datetime]:
    grid = pl.DataFrame({"open_time": expected_grid(start, end, interval)})
    if existing is not None and existing.height:
        grid = grid.join(existing.select("open_time"), on="open_time", how="anti")
    return list(grid["open_time"].to_list())


def _restrict(
    batch_raw: pl.DataFrame, candles: pl.DataFrame, start: datetime, end: datetime
) -> tuple[pl.DataFrame, pl.DataFrame]:
    in_range_raw = batch_raw.filter(
        pl.col("open_time_parsed").is_null()
        | ((pl.col("open_time_parsed") >= start) & (pl.col("open_time_parsed") < end))
    )
    in_range = candles.filter((pl.col("open_time") >= start) & (pl.col("open_time") < end))
    return in_range_raw, in_range


def collect_klines(
    ctx: MarketContext,
    *,
    instrument: Instrument,
    data_type: str,
    timeframe: str,
    start: datetime,
    end: datetime,
    missing: list[datetime],
    use_rest: bool,
    refresh: bool,
    prices_positive: bool = True,
) -> tuple[pl.DataFrame, pl.DataFrame, BatchStats, FetchReport, dict[str, Any]]:
    """Fetch and normalise klines covering ``missing`` open times (archive, then REST)."""
    now = ctx.clock()
    stats = BatchStats()
    raws: list[pl.DataFrame] = []
    candles: list[pl.DataFrame] = []
    report = FetchReport()
    extra: dict[str, Any] = {"rest_requests": 0, "clock_drift_ms": None}

    def add_archive_files(files: Sequence[FetchedArchive]) -> None:
        for f, table in read_tables(ctx.archive, report, KLINE_COLUMNS, files):
            nb = normalize_klines(
                table.frame,
                timeframe,
                source=SOURCE_ARCHIVE,
                source_uri=f.url,
                source_sha256=f.sha256,
                retrieved_at=file_retrieved_at(f),
                now=now,
                ingested_at=now,
                prices_positive=prices_positive,
            )
            raw_part, cand_part = _restrict(nb.raw, nb.candles, start, end)
            stats.merge(nb.stats)
            raws.append(raw_part)
            candles.append(cand_part)

    if missing:
        report = fetch_archive_days(
            ctx.archive,
            instrument=instrument,
            data_type=data_type,
            interval=timeframe,
            days=days_of(missing),
            today=now.date(),
            refresh=refresh,
        )
        add_archive_files(report.fetched)
        # Monthly archive files occasionally lack whole days that the daily files contain
        # (seen for USD-M mark/index/premium klines): retry still-missing days as daily files.
        have = set(pl.concat(candles)["open_time"].to_list()) if candles else set()
        n_before = len(report.fetched)
        retried = fetch_daily(
            ctx.archive,
            report,
            instrument=instrument,
            data_type=data_type,
            interval=timeframe,
            days=[d for d in days_of(t for t in missing if t not in have) if d < now.date()],
            refresh=refresh,
        )
        report.daily_fallback_days += [d.isoformat() for d in retried]
        add_archive_files(report.fetched[n_before:])
    got = pl.concat(candles) if candles else empty_candles()
    have = set(got["open_time"].to_list())
    still = [t for t in missing if t not in have]
    rest = ctx.rest_for(instrument) if use_rest and data_type == "klines" else None
    if still and rest is not None:
        t0 = ctx.clock()
        server_ms = rest.server_time_ms()
        t1 = ctx.clock()
        local_ms = (to_ms(t0) + to_ms(t1)) // 2  # midpoint of the request
        extra["clock_drift_ms"] = abs(server_ms - local_ms)
        for gs, ge in _runs(still, interval_delta(timeframe)):
            rows = rest.klines_range(
                instrument.symbol, timeframe, int(gs.timestamp() * 1000), int(ge.timestamp() * 1000)
            )
            extra["rest_requests"] += 1
            uri = f"{rest.http.base_url}{rest._prefix}/klines?symbol={instrument.symbol}&interval={timeframe}"
            nb = normalize_klines(
                json_rows_to_raw(rows, KLINE_COLUMNS),
                timeframe,
                source=rest.source_id,
                source_uri=uri,
                now=ctx.clock(),
                ingested_at=now,
                retrieved_at=now,
                prices_positive=prices_positive,
            )
            raw_part, cand_part = _restrict(nb.raw, nb.candles, start, end)
            stats.merge(nb.stats)
            raws.append(raw_part)
            candles.append(cand_part)
    all_candles = pl.concat(candles) if candles else empty_candles()
    all_candles, dups, conflicts = dedupe_first(all_candles, "open_time", CANDLE_VALUE_COLUMNS)
    stats.duplicates += dups
    stats.duplicate_conflicts += conflicts
    all_raw = pl.concat(raws) if raws else pl.DataFrame(schema=RAW_KLINE_SCHEMA)
    return all_raw, all_candles.sort("open_time"), stats, report, extra


def _runs(times: list[datetime], step: timedelta) -> list[tuple[datetime, datetime]]:
    """Contiguous runs of sorted times as half-open ranges."""
    ts = sorted(times)
    if not ts:
        return []
    out: list[tuple[datetime, datetime]] = []
    a = prev = ts[0]
    for t in ts[1:]:
        if t - prev != step:
            out.append((a, prev + step))
            a = t
        prev = t
    out.append((a, prev + step))
    return out


def resample_check(
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    *,
    instrument: Instrument,
    timeframe: str,
    native: pl.DataFrame,
    base_timeframe: str = "1h",
) -> pl.DataFrame | None:
    """Compare native ``timeframe`` candles with ones resampled from ``base_timeframe``."""
    if timeframe == base_timeframe:
        return None
    if interval_ms(timeframe) <= interval_ms(base_timeframe):
        return None
    _, base = latest_frame(conn, store, instrument.dataset_id("candles", base_timeframe))
    if base is None or base.height == 0:
        return None
    resampled = resample_candles(base, base_timeframe, timeframe)
    return compare_candles(native, resampled)


def ingest_candles(
    ctx: MarketContext,
    instrument: Instrument,
    timeframe: str,
    start: datetime,
    end: datetime,
    *,
    force: bool = False,
    use_rest: bool = True,
    refresh_archive: bool = False,
) -> CandleIngestResult:
    """Ingest closed candles for ``[start, end)``; idempotent; fills gaps where sources can."""
    check_timeframe(timeframe)
    conn, store = ctx.conn, ctx.store
    now = ctx.clock()
    start = floor_time(ensure_utc(start), timeframe)
    end = min(ensure_utc(end), floor_time(now, timeframe))
    if end <= start:
        raise ValueError(f"empty closed-candle range [{start}, {end})")
    params = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "timeframe": timeframe,
        "force": force,
        "use_rest": use_rest,
    }
    job = JobRecorder(
        conn,
        job_type="market.ingest_candles",
        source_id=SOURCE_ARCHIVE,
        instrument_id=instrument.instrument_id,
        params=params,
        clock=ctx.clock,
    )
    scope = ErrorScope(ctx)
    norm_id = instrument.dataset_id("candles", timeframe)
    raw_id = instrument.dataset_id("raw_klines", timeframe)
    _, existing = latest_frame(conn, store, norm_id)
    missing_before = _missing_times(existing, start, end, timeframe)
    targets = _missing_times(None, start, end, timeframe) if force else missing_before
    raw_batch, batch, stats, fetch_report, extra = collect_klines(
        ctx,
        instrument=instrument,
        data_type="klines",
        timeframe=timeframe,
        start=start,
        end=end,
        missing=targets,
        use_rest=use_rest,
        refresh=refresh_archive,
    )
    sources = [
        {"kind": "url", "ref": f.url, "content_hash": f.sha256} for f in fetch_report.fetched
    ]
    raw_write: SeriesWrite | None = None
    if raw_batch.height:
        raw_write = append_series(
            conn,
            store,
            dataset_id=raw_id,
            dataset_kind="klines_raw",
            layer="raw",
            incoming=raw_batch,
            key=["source", *KLINE_COLUMNS],
            value_columns=[],
            schema_version=RAW_KLINE_SCHEMA_VERSION,
            time_column="open_time_parsed",
            instrument=instrument,
            timeframe=timeframe,
            source_id=SOURCE_ARCHIVE,
            metadata={"description": "Binance kline rows exactly as received (strings)"},
        )
    raw_ref = store.get(conn, raw_id)
    norm_write = append_series(
        conn,
        store,
        dataset_id=norm_id,
        dataset_kind="candles",
        layer="normalized",
        incoming=batch,
        key="open_time",
        value_columns=CANDLE_VALUE_COLUMNS,
        schema_version=CANDLE_SCHEMA_VERSION,
        time_column="open_time",
        instrument=instrument,
        timeframe=timeframe,
        source_id=SOURCE_ARCHIVE,
        parent_refs=[raw_ref.ref()] if raw_ref else [],
        metadata={"close_time": "exclusive", "closed_candles_only": True},
    )
    norm = norm_write.stored
    final = store.read(norm) if norm is not None else empty_candles()
    missing_after = _missing_times(final, start, end, timeframe)
    mismatches = resample_check(
        conn, store, instrument=instrument, timeframe=timeframe, native=final
    )
    errors = scope.errors()
    rest_backed = use_rest and ctx.rest_for(instrument) is not None
    stale_after = None  # staleness only matters when the requested range reaches "now"
    if end >= floor_time(now, timeframe) - interval_delta(timeframe):
        stale_after = (
            2 * interval_delta(timeframe)
            if rest_backed
            else ARCHIVE_STALE_AFTER + interval_delta(timeframe)
        )
    assess_end = end if rest_backed else max(start, min(end, publication_horizon(now)))
    report = assess_candles(
        final,
        instrument=instrument,
        timeframe=timeframe,
        start=start,
        end=assess_end,
        now=now,
        stale_after=stale_after,
        batch=stats,
        api_errors=errors,
        dataset=norm,
        resample_mismatches=mismatches,
        conflicts=norm_write.conflicts,
        clock_drift_ms=extra["clock_drift_ms"],
    )
    report_id = persist_report(conn, report, instrument=instrument, job_id=job.job_id)
    refs: list[str] = []
    if norm is not None:
        refs.append(
            publish_reference(
                conn,
                norm,
                kind="candles",
                instrument=instrument,
                timeframe=timeframe,
                time_end_exclusive=final["close_time"].max() if final.height else None,  # type: ignore[arg-type]
                quality_report_id=report_id,
                sources=sources[:200],
                producer="engine01.market.candles",
            )
        )
    if raw_ref is not None:
        refs.append(
            publish_reference(
                conn,
                raw_ref,
                kind="candles",
                instrument=instrument,
                timeframe=timeframe,
                quality_report_id=report_id,
                sources=sources[:200],
                producer="engine01.market.candles",
            )
        )
    job.record_api_errors(errors)
    status = "partial" if fetch_report.failed else "succeeded"
    details = {
        "batch": stats.as_dict(),
        "fetch": fetch_report.as_dict(),
        "rest_requests": extra["rest_requests"],
        "clock_drift_ms": extra["clock_drift_ms"],
        "conflicts": norm_write.conflicts,
        "conflict_examples": norm_write.conflict_examples,
        "resample_mismatches": None if mismatches is None else mismatches.height,
        "raw_new_version": bool(raw_write and raw_write.new_version),
        "api_errors": len(errors),
        "assessed_until": assess_end.isoformat(),
    }
    job.finish(
        status,
        rows_ingested=norm_write.added_rows,
        result={
            **details,
            "dataset": norm.ref() if norm else None,
            "quality_report_id": report_id,
            "missing_before": len(missing_before),
            "missing_after": len(missing_after),
        },
    )
    log_event(
        log,
        "candles_ingested",
        instrument=instrument.instrument_id,
        timeframe=timeframe,
        added=norm_write.added_rows,
        version=norm.dataset_version if norm else None,
        missing_after=len(missing_after),
        quality=report.status,
    )
    return CandleIngestResult(
        job_id=job.job_id,
        instrument_id=instrument.instrument_id,
        timeframe=timeframe,
        start=start,
        end=end,
        status=status,
        normalized=norm,
        raw=raw_ref,
        new_version=norm_write.new_version,
        rows_added=norm_write.added_rows,
        missing_before=len(missing_before),
        missing_after=len(missing_after),
        quality_report_id=report_id,
        quality_status=report.status,
        reference_ids=refs,
        details=details,
    )


def detect_gaps(
    conn: psycopg.Connection[Any], store: DatasetStore, instrument: Instrument, timeframe: str
) -> tuple[StoredDataset | None, list[tuple[datetime, datetime]]]:
    """Gaps inside the stored range of the normalized candle dataset."""
    ref, frame = latest_frame(conn, store, instrument.dataset_id("candles", timeframe))
    if ref is None or frame is None or frame.height == 0:
        return ref, []
    first: datetime = frame["open_time"].min()  # type: ignore[assignment]
    last: datetime = frame["close_time"].max()  # type: ignore[assignment]
    return ref, find_gaps(frame["open_time"], first, last, timeframe)


def backfill_candles(
    ctx: MarketContext, instrument: Instrument, timeframe: str, *, use_rest: bool = True
) -> list[CandleIngestResult]:
    """Detect gaps in the stored series and ingest each gap range (archive, then REST)."""
    _, gaps = detect_gaps(ctx.conn, ctx.store, instrument, timeframe)
    return [ingest_candles(ctx, instrument, timeframe, a, b, use_rest=use_rest) for a, b in gaps]

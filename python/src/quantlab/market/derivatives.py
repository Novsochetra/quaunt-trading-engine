"""Derivatives collector (USD-M perpetual): funding, open interest, mark/index/premium klines,
spot-perp basis and ``DerivativesSnapshot``.

Sources (archive only from this environment; ``fapi`` is geo-blocked, ADR 0005):

* ``fundingRate`` - **monthly** zips only (no daily files): ``calc_time`` (ms, a few ms after
  the funding boundary), ``funding_interval_hours``, ``last_funding_rate``. The current month
  is therefore unavailable until the archive publishes it (reported, never estimated).
* ``metrics`` - daily zips, 5-minute observations: ``sum_open_interest`` (base, BTC),
  ``sum_open_interest_value`` (quote, USDT) and long/short ratios. Rows can be out of order.
* ``markPriceKlines`` / ``indexPriceKlines`` / ``premiumIndexKlines`` - kline format.
* Liquidations: no public archive; always ``status='unavailable'`` with null values.

Normalized series (first-write-wins, idempotent; raw strings kept in ``raw_*`` datasets):

* ``funding_rates.*``: ``funding_time`` (nominal: ``calc_time`` rounded to the hour),
  ``calc_time`` (exact), ``funding_interval_hours``, ``funding_rate`` (fraction per interval).
* ``open_interest.*.5m``: ``observed_at``, ``open_interest_base``, ``open_interest_quote``,
  ``top_trader_ls_ratio_accounts``, ``top_trader_ls_ratio_positions``, ``ls_ratio_accounts``,
  ``taker_ls_volume_ratio``. Usable at ``observed_at``.
* ``{mark_price,index_price,premium_index}_klines.*.<tf>``: canonical candle schema.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import polars as pl
import psycopg

from quantlab.common import contract_store
from quantlab.common.datasets import DatasetStore, StoredDataset
from quantlab.common.hashing import deterministic_id
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import ensure_utc, floor_time, interval_delta, to_iso_z
from quantlab.contracts import from_payload
from quantlab.contracts.generated.derivatives_snapshot_schema import DerivativesSnapshot
from quantlab.market.candles import (
    CANDLE_SCHEMA_VERSION,
    CANDLE_VALUE_COLUMNS,
    RAW_KLINE_SCHEMA_VERSION,
    UTC_US,
    BatchStats,
    record_order_stats,
)
from quantlab.market.collector import (
    ARCHIVE_STALE_AFTER,
    ErrorScope,
    MarketContext,
    collect_klines,
    days_of,
    fetch_archive_days,
    file_retrieved_at,
    publication_horizon,
    read_tables,
)
from quantlab.market.instruments import (
    PERP_BTCUSDT,
    PRODUCER_VERSION,
    SOURCE_ARCHIVE,
    SPOT_BTCUSDT,
    Instrument,
)
from quantlab.market.jobs import JobRecorder
from quantlab.market.parsing import (
    FUNDING_COLUMNS,
    KLINE_COLUMNS,
    METRICS_COLUMNS,
    epoch_to_us,
    parse_float,
    parse_int,
    parse_text_utc,
)
from quantlab.market.quality import assess_candles, assess_series, grid_missing, persist_report
from quantlab.market.series import append_series, latest_frame, publish_reference

FUNDING_SCHEMA_VERSION = "funding_rates/1"
OI_SCHEMA_VERSION = "open_interest/1"
RAW_TABLE_SCHEMA_VERSION = "raw_table/1"
FUNDING_STEP = timedelta(hours=8)
OI_STEP = timedelta(minutes=5)
HOUR_US = 3_600_000_000
FUNDING_VALUES = ("calc_time", "funding_interval_hours", "funding_rate")
OI_VALUES = (
    "open_interest_base",
    "open_interest_quote",
    "top_trader_ls_ratio_accounts",
    "top_trader_ls_ratio_positions",
    "ls_ratio_accounts",
    "taker_ls_volume_ratio",
)
KLINE_KINDS = {
    "mark_price": "markPriceKlines",
    "index_price": "indexPriceKlines",
    "premium_index": "premiumIndexKlines",
}


@dataclass(frozen=True)
class Normalized:
    frame: pl.DataFrame
    stats: BatchStats
    drift_ms: int | None


def normalize_funding(raw: pl.DataFrame, source_uri: str) -> Normalized:
    """Validate funding rows; ``funding_time`` = ``calc_time`` rounded to the nearest hour."""
    stats = BatchStats(rows_received=raw.height)
    df = raw.with_columns(
        _ct=parse_int("calc_time"),
        _h=parse_int("funding_interval_hours"),
        _r=parse_float("last_funding_rate"),
    ).with_columns(_ct_us=epoch_to_us(pl.col("_ct")))
    err = (
        pl.when(pl.any_horizontal(pl.col(c).is_null() for c in ("_ct", "_h", "_r")))
        .then(pl.lit("unparseable"))
        .when(pl.col("_h") <= 0)
        .then(pl.lit("non_positive_interval"))
        .otherwise(None)
    )
    df = df.with_columns(_err=err)
    _count_bad(df, stats, source_uri)
    good = df.filter(pl.col("_err").is_null())
    record_order_stats(good["_ct_us"], stats)
    nominal = ((pl.col("_ct_us") + HOUR_US // 2) // HOUR_US) * HOUR_US
    out = good.select(
        nominal.cast(UTC_US).alias("funding_time"),
        pl.col("_ct_us").cast(UTC_US).alias("calc_time"),
        pl.col("_h").alias("funding_interval_hours"),
        pl.col("_r").alias("funding_rate"),
        pl.lit(source_uri).alias("source_uri"),
    )
    drift = (
        good.select(((pl.col("_ct_us") - nominal).abs() // 1000).max()).item()
        if good.height
        else None
    )
    return _finish(out, "funding_time", FUNDING_VALUES, stats, drift)


def normalize_metrics(raw: pl.DataFrame, source_uri: str, symbol: str) -> Normalized:
    """Validate open-interest ``metrics`` rows (5-minute observations)."""
    stats = BatchStats(rows_received=raw.height)
    df = raw.with_columns(
        _t=parse_text_utc("create_time"),
        _oi=parse_float("sum_open_interest"),
        _oiv=parse_float("sum_open_interest_value"),
        _a=parse_float("count_toptrader_long_short_ratio"),
        _p=parse_float("sum_toptrader_long_short_ratio"),
        _g=parse_float("count_long_short_ratio"),
        _tk=parse_float("sum_taker_long_short_vol_ratio"),
    )
    err = (
        pl.when(pl.col("_t").is_null() | pl.col("_oi").is_null() | pl.col("_oiv").is_null())
        .then(pl.lit("unparseable"))
        .when(pl.col("symbol") != symbol)
        .then(pl.lit("wrong_symbol"))
        .when((pl.col("_oi") < 0) | (pl.col("_oiv") < 0))
        .then(pl.lit("negative_open_interest"))
        .otherwise(None)
    )
    df = df.with_columns(_err=err)
    _count_bad(df, stats, source_uri)
    good = df.filter(pl.col("_err").is_null())
    t_us = pl.col("_t").cast(pl.Int64)
    record_order_stats(good.select(t_us).to_series(), stats)
    step = int(OI_STEP.total_seconds() * 1_000_000)
    drift = (
        good.select(((t_us - ((t_us + step // 2) // step) * step).abs() // 1000).max()).item()
        if good.height
        else None
    )
    out = good.select(
        pl.col("_t").alias("observed_at"),
        pl.col("_oi").alias("open_interest_base"),
        pl.col("_oiv").alias("open_interest_quote"),
        pl.col("_a").alias("top_trader_ls_ratio_accounts"),
        pl.col("_p").alias("top_trader_ls_ratio_positions"),
        pl.col("_g").alias("ls_ratio_accounts"),
        pl.col("_tk").alias("taker_ls_volume_ratio"),
        pl.lit(source_uri).alias("source_uri"),
    )
    return _finish(out, "observed_at", OI_VALUES, stats, drift)


def _count_bad(df: pl.DataFrame, stats: BatchStats, source_uri: str) -> None:
    bad = df.filter(pl.col("_err").is_not_null())
    stats.malformed = bad.height
    if bad.height:
        counts = bad.group_by("_err").len().sort("_err")
        stats.malformed_by_reason = {
            str(r["_err"]): int(r["len"]) for r in counts.iter_rows(named=True)
        }
        stats.malformed_examples = [
            f"{source_uri}#row{r['row_number']}: {r['_err']}"
            for r in bad.head(5).iter_rows(named=True)
        ]


def _finish(
    out: pl.DataFrame, key: str, values: tuple[str, ...], stats: BatchStats, drift: Any
) -> Normalized:
    unique = out.unique(subset=[key], keep="first", maintain_order=True)
    stats.duplicates = out.height - unique.height
    if stats.duplicates:
        stats.duplicate_conflicts = (
            out.unique(subset=[key, *values], maintain_order=True).height - unique.height
        )
    stats.rows_valid = unique.height
    stats.max_boundary_drift_ms = None if drift is None else int(drift)
    return Normalized(unique.sort(key), stats, None if drift is None else int(drift))


def raw_rows(
    frame: pl.DataFrame, *, source_uri: str, sha256: str | None, retrieved_at: datetime
) -> pl.DataFrame:
    return frame.with_columns(
        pl.lit(SOURCE_ARCHIVE).alias("source"),
        pl.lit(source_uri).alias("source_uri"),
        pl.lit(sha256, pl.String).alias("source_sha256"),
        pl.lit(retrieved_at).cast(UTC_US).alias("retrieved_at"),
    )


@dataclass(frozen=True)
class SeriesIngestResult:
    job_id: str
    kind: str
    dataset: StoredDataset | None
    new_version: bool
    rows_added: int
    quality_report_id: str
    quality_status: str
    details: dict[str, Any]


def _ingest_point_series(
    ctx: MarketContext,
    *,
    instrument: Instrument,
    kind: str,
    data_type: str,
    columns: tuple[str, ...],
    normalize: Callable[[pl.DataFrame, str], Normalized],
    time_col: str,
    values: tuple[str, ...],
    step: timedelta,
    schema_version: str,
    suffix: str | None,
    start: datetime,
    end: datetime,
    monthly: bool,
    daily: bool,
    force: bool,
    outlier_column: str | None,
) -> SeriesIngestResult:
    conn, store = ctx.conn, ctx.store
    now = ctx.clock()
    s, e = ensure_utc(start), min(ensure_utc(end), now)
    job = JobRecorder(
        conn,
        job_type=f"market.ingest_{kind}",
        source_id=SOURCE_ARCHIVE,
        instrument_id=instrument.instrument_id,
        params={"start": s.isoformat(), "end": e.isoformat(), "force": force},
        clock=ctx.clock,
    )
    scope = ErrorScope(ctx)
    norm_id = instrument.dataset_id(kind, suffix)
    raw_id = instrument.dataset_id(f"raw_{kind}", suffix)
    _, existing = latest_frame(conn, store, norm_id)
    present = (
        existing[time_col] if existing is not None and not force else pl.Series([], dtype=UTC_US)
    )
    _, gaps = grid_missing(present, s, e, step)
    needed: list[datetime] = []
    for a, b in gaps:  # one representative timestamp per day touched by a gap
        t = a
        while t < b:
            needed.append(t)
            t = datetime(t.year, t.month, t.day, tzinfo=t.tzinfo) + timedelta(days=1)
        needed.append(b - timedelta(microseconds=1))
    report = fetch_archive_days(
        ctx.archive,
        instrument=instrument,
        data_type=data_type,
        interval=None,
        days=days_of(needed),
        today=now.date(),
        monthly=monthly,
        daily=daily,
    )
    stats = BatchStats()
    drift: int | None = None
    frames, raws = [], []
    for f, table in read_tables(ctx.archive, report, columns):
        n = normalize(table.frame, f.url)
        stats.merge(n.stats)
        if n.drift_ms is not None:
            drift = max(drift or 0, n.drift_ms)
        frames.append(n.frame.filter((pl.col(time_col) >= s) & (pl.col(time_col) < e)))
        raws.append(
            raw_rows(
                table.frame, source_uri=f.url, sha256=f.sha256, retrieved_at=file_retrieved_at(f)
            )
        )
    if raws:
        append_series(
            conn,
            store,
            dataset_id=raw_id,
            dataset_kind=f"{kind}_raw",
            layer="raw",
            incoming=pl.concat(raws),
            key=["source", *columns],
            value_columns=[],
            schema_version=RAW_TABLE_SCHEMA_VERSION,
            time_column="retrieved_at",
            instrument=instrument,
            timeframe=None,
            source_id=SOURCE_ARCHIVE,
            metadata={"columns": list(columns), "description": "archive rows exactly as received"},
        )
    raw_ref = store.get(conn, raw_id)
    incoming = pl.concat(frames) if frames else None
    conflicts, added, new_version = 0, 0, False
    norm = store.get(conn, norm_id)
    if incoming is not None and incoming.height:
        incoming = incoming.unique(subset=[time_col], keep="first", maintain_order=True)
        w = append_series(
            conn,
            store,
            dataset_id=norm_id,
            dataset_kind=kind,
            layer="normalized",
            incoming=incoming,
            key=time_col,
            value_columns=values,
            schema_version=schema_version,
            time_column=time_col,
            instrument=instrument,
            timeframe=suffix if suffix in ("5m", "1h", "4h") else None,
            source_id=SOURCE_ARCHIVE,
            parent_refs=[raw_ref.ref()] if raw_ref else [],
        )
        norm, conflicts, added, new_version = w.stored, w.conflicts, w.added_rows, w.new_version
    final = store.read(norm) if norm is not None else pl.DataFrame(schema={time_col: UTC_US})
    errors = scope.errors()
    stale_after = ARCHIVE_STALE_AFTER + (timedelta(days=31) if not daily else step)
    horizon = publication_horizon(now, monthly_only=not daily)
    assess_end = min(e, horizon)
    q = assess_series(
        final,
        instrument=instrument,
        dataset_kind=kind,
        time_column=time_col,
        key=[time_col],
        start=s,
        end=max(assess_end, s),
        now=now,
        step=step,
        value_column=outlier_column,
        stale_after=stale_after if e >= now - step else None,
        batch=stats,
        api_errors=errors,
        dataset=norm,
        drift_ms=drift,
        conflicts=conflicts,
        timeframe="5m" if suffix == "5m" else None,
    )
    report_id = persist_report(conn, q, instrument=instrument, job_id=job.job_id)
    contract_kind = "funding_rates" if kind == "funding_rates" else "open_interest"
    for ref in (norm, raw_ref):
        if ref is not None:
            publish_reference(
                conn,
                ref,
                kind=contract_kind,
                instrument=instrument,
                timeframe="5m" if suffix == "5m" else None,
                quality_report_id=report_id,
                producer="engine01.market.derivatives",
            )
    job.record_api_errors(errors)
    details = {
        "batch": stats.as_dict(),
        "fetch": report.as_dict(),
        "conflicts": conflicts,
        "max_drift_ms": drift,
        "assessed_until": max(assess_end, s).isoformat(),
    }
    job.finish(
        "partial" if report.failed else "succeeded",
        rows_ingested=added,
        result={**details, "dataset": norm.ref() if norm else None, "quality_report_id": report_id},
    )
    return SeriesIngestResult(
        job.job_id, kind, norm, new_version, added, report_id, q.status, details
    )


def ingest_funding(
    ctx: MarketContext,
    start: datetime,
    end: datetime,
    *,
    instrument: Instrument = PERP_BTCUSDT,
    force: bool = False,
) -> SeriesIngestResult:
    return _ingest_point_series(
        ctx,
        instrument=instrument,
        kind="funding_rates",
        data_type="fundingRate",
        columns=FUNDING_COLUMNS,
        normalize=normalize_funding,
        time_col="funding_time",
        values=FUNDING_VALUES,
        step=FUNDING_STEP,
        schema_version=FUNDING_SCHEMA_VERSION,
        suffix=None,
        start=start,
        end=end,
        monthly=True,
        daily=False,
        force=force,
        outlier_column=None,
    )


def ingest_open_interest(
    ctx: MarketContext,
    start: datetime,
    end: datetime,
    *,
    instrument: Instrument = PERP_BTCUSDT,
    force: bool = False,
) -> SeriesIngestResult:
    return _ingest_point_series(
        ctx,
        instrument=instrument,
        kind="open_interest",
        data_type="metrics",
        columns=METRICS_COLUMNS,
        normalize=lambda raw, uri: normalize_metrics(raw, uri, instrument.symbol),
        time_col="observed_at",
        values=OI_VALUES,
        step=OI_STEP,
        schema_version=OI_SCHEMA_VERSION,
        suffix="5m",
        start=start,
        end=end,
        monthly=False,
        daily=True,
        force=force,
        outlier_column="open_interest_base",
    )


def ingest_derivative_klines(
    ctx: MarketContext,
    kind: str,
    timeframe: str,
    start: datetime,
    end: datetime,
    *,
    instrument: Instrument = PERP_BTCUSDT,
    force: bool = False,
) -> SeriesIngestResult:
    """Ingest mark / index / premium-index klines (``kind`` in :data:`KLINE_KINDS`)."""
    if kind not in KLINE_KINDS:
        raise ValueError(f"kind must be one of {sorted(KLINE_KINDS)}")
    conn, store = ctx.conn, ctx.store
    now = ctx.clock()
    s = floor_time(ensure_utc(start), timeframe)
    e = min(ensure_utc(end), floor_time(now, timeframe))
    job = JobRecorder(
        conn,
        job_type=f"market.ingest_{kind}_klines",
        source_id=SOURCE_ARCHIVE,
        instrument_id=instrument.instrument_id,
        params={
            "start": s.isoformat(),
            "end": e.isoformat(),
            "timeframe": timeframe,
            "force": force,
        },
        clock=ctx.clock,
    )
    scope = ErrorScope(ctx)
    norm_id = instrument.dataset_id(f"{kind}_klines", timeframe)
    raw_id = instrument.dataset_id(f"raw_{kind}_klines", timeframe)
    _, existing = latest_frame(conn, store, norm_id)
    present = (
        existing["open_time"] if existing is not None and not force else pl.Series([], dtype=UTC_US)
    )
    expected, gaps = grid_missing(present, s, e, interval_delta(timeframe))
    missing = [
        t
        for a, b in gaps
        for t in pl.datetime_range(
            a, b, interval_delta(timeframe), closed="left", eager=True
        ).to_list()
    ]
    raw, batch, stats, report, _ = collect_klines(
        ctx,
        instrument=instrument,
        data_type=KLINE_KINDS[kind],
        timeframe=timeframe,
        start=s,
        end=e,
        missing=missing,
        use_rest=False,
        refresh=False,
        prices_positive=kind != "premium_index",
    )
    if raw.height:
        append_series(
            conn,
            store,
            dataset_id=raw_id,
            dataset_kind=f"{kind}_klines_raw",
            layer="raw",
            incoming=raw,
            key=["source", *KLINE_COLUMNS],
            value_columns=[],
            schema_version=RAW_KLINE_SCHEMA_VERSION,
            time_column="open_time_parsed",
            instrument=instrument,
            timeframe=timeframe,
            source_id=SOURCE_ARCHIVE,
        )
    raw_ref = store.get(conn, raw_id)
    w = append_series(
        conn,
        store,
        dataset_id=norm_id,
        dataset_kind=f"{kind}_klines",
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
    )
    norm = w.stored
    final = store.read(norm) if norm else batch
    errors = scope.errors()
    assess_end = max(s, min(e, publication_horizon(now)))
    q = assess_candles(
        final,
        instrument=instrument,
        timeframe=timeframe,
        start=s,
        end=assess_end,
        now=now,
        stale_after=ARCHIVE_STALE_AFTER + interval_delta(timeframe)
        if e >= floor_time(now, timeframe) - interval_delta(timeframe)
        else None,
        batch=stats,
        api_errors=errors,
        dataset=norm,
        conflicts=w.conflicts,
        prices_positive=kind != "premium_index",
        dataset_kind=f"{kind}_klines",
    )
    report_id = persist_report(conn, q, instrument=instrument, job_id=job.job_id)
    for ref in (norm, raw_ref):
        if ref is not None:
            publish_reference(
                conn,
                ref,
                kind=kind,
                instrument=instrument,
                timeframe=timeframe,
                quality_report_id=report_id,
                producer="engine01.market.derivatives",
            )
    job.record_api_errors(errors)
    details = {
        "batch": stats.as_dict(),
        "fetch": report.as_dict(),
        "expected": expected,
        "assessed_until": assess_end.isoformat(),
    }
    job.finish(
        "partial" if report.failed else "succeeded",
        rows_ingested=w.added_rows,
        result={**details, "dataset": norm.ref() if norm else None, "quality_report_id": report_id},
    )
    return SeriesIngestResult(
        job.job_id, kind, norm, w.new_version, w.added_rows, report_id, q.status, details
    )


# -- basis & snapshot ---------------------------------------------------------------------------
def compute_basis(spot: pl.DataFrame, perp: pl.DataFrame) -> pl.DataFrame:
    """Perp-minus-spot basis (bps) for bars closing at the same time (point-in-time aligned).

    Only bars present in both series are returned (inner join on ``close_time``).
    """
    j = perp.select("open_time", "close_time", pl.col("close").alias("perp_close")).join(
        spot.select("close_time", pl.col("close").alias("spot_close")), on="close_time", how="inner"
    )
    return j.with_columns(
        basis_bps=(pl.col("perp_close") - pl.col("spot_close")) / pl.col("spot_close") * 10_000
    ).sort("close_time")


def decimal_str(x: float) -> str:
    """Float -> plain decimal string (shortest round-trip repr; never exponent notation)."""
    return format(Decimal(repr(float(x))), "f")


def _latest_at_or_before(
    frame: pl.DataFrame | None, col: str, as_of: datetime
) -> dict[str, Any] | None:
    if frame is None or frame.height == 0:
        return None
    sub = frame.filter(pl.col(col) <= as_of)
    if sub.height == 0:
        return None
    return sub.sort(col).row(-1, named=True)


def build_derivatives_snapshot(
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    *,
    perp: Instrument = PERP_BTCUSDT,
    spot: Instrument = SPOT_BTCUSDT,
    timeframe: str = "1h",
    as_of: datetime | None = None,
    publish: bool = True,
) -> DerivativesSnapshot:
    """Point-in-time derivatives state at ``as_of`` (default: last closed perp candle)."""
    _, perp_c = latest_frame(conn, store, perp.dataset_id("candles", timeframe))
    _, spot_c = latest_frame(conn, store, spot.dataset_id("candles", timeframe))
    if as_of is None:
        if perp_c is None or perp_c.height == 0:
            raise ValueError("no perp candles; pass as_of explicitly")
        as_of = perp_c["close_time"].max()  # type: ignore[assignment]
    assert as_of is not None
    as_of = ensure_utc(as_of)
    sources: list[dict[str, Any]] = []

    def src(ds_id: str) -> pl.DataFrame | None:
        ref, frame = latest_frame(conn, store, ds_id)
        if ref is not None:
            sources.append(
                {
                    "kind": "dataset",
                    "ref": f"{ref.dataset_id}@{ref.dataset_version}",
                    "content_hash": ref.content_hash,
                }
            )
        return frame

    # point-in-time on calc_time (when the rate was known), not the nominal funding_time
    fund = _latest_at_or_before(src(perp.dataset_id("funding_rates")), "calc_time", as_of)
    oi = _latest_at_or_before(src(perp.dataset_id("open_interest", "5m")), "observed_at", as_of)
    mark = _latest_at_or_before(
        src(perp.dataset_id("mark_price_klines", timeframe)), "close_time", as_of
    )
    index = _latest_at_or_before(
        src(perp.dataset_id("index_price_klines", timeframe)), "close_time", as_of
    )
    basis_row = None
    if perp_c is not None and spot_c is not None:
        basis_row = _latest_at_or_before(compute_basis(spot_c, perp_c), "close_time", as_of)

    funding: dict[str, Any] = {"value": None, "funding_time": None, "status": "unavailable"}
    if fund is not None:
        age = as_of - fund["funding_time"]
        funding = {
            "value": float(fund["funding_rate"]),
            "funding_time": to_iso_z(fund["funding_time"]),
            "status": "observed"
            if age <= timedelta(hours=int(fund["funding_interval_hours"]))
            else "delayed",
        }
    open_interest: dict[str, Any] = {
        "value_base": None,
        "value_quote": None,
        "observed_at": None,
        "status": "unavailable",
    }
    if oi is not None:
        open_interest = {
            "value_base": float(oi["open_interest_base"]),
            "value_quote": float(oi["open_interest_quote"]),
            "observed_at": to_iso_z(oi["observed_at"]),
            "status": "observed" if as_of - oi["observed_at"] <= 3 * OI_STEP else "delayed",
        }
    basis: dict[str, Any] = {"value": None, "spot_reference_time": None, "status": "unavailable"}
    if basis_row is not None:
        basis = {
            "value": float(basis_row["basis_bps"]),
            "spot_reference_time": to_iso_z(basis_row["close_time"]),
            "status": "derived" if basis_row["close_time"] == as_of else "delayed",
        }
    snapshot_id = deterministic_id(
        "dsnap", perp.instrument_id, timeframe, to_iso_z(as_of), sorted(x["ref"] for x in sources)
    )
    payload = {
        "schema_version": "1.0.0",
        "snapshot_id": snapshot_id,
        "instrument": perp.ref(),
        "as_of": to_iso_z(as_of),
        "funding_rate": funding,
        "open_interest": open_interest,
        "mark_price": decimal_str(mark["close"]) if mark else None,
        "index_price": decimal_str(index["close"]) if index else None,
        "basis_bps": basis,
        "liquidations": {
            "long_quote": None,
            "short_quote": None,
            "window": None,
            "status": "unavailable",
        },
        "provenance": provenance(
            "engine01.market.derivatives",
            PRODUCER_VERSION,
            sources=sources,
            notes="liquidations: no public archive -> unavailable (never estimated)",
        ),
    }
    existing = contract_store.get(conn, DerivativesSnapshot, snapshot_id)
    if existing is not None:
        return existing
    snap = from_payload(DerivativesSnapshot, payload)
    if publish:
        contract_store.publish(conn, snap)
    return snap

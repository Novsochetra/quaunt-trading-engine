"""Trade collector: Binance aggTrades (archive) with aggressor side, and bar-level aggregates.

Normalized aggTrades (one dataset per UTC day: ``agg_trades.<venue>.<market>.<symbol>.<date>``):

================  ===================  =============================================
agg_trade_id      Int64                Binance aggregate trade id (unique, increasing)
price             Float64              quote per base
quantity          Float64              base quantity
first_trade_id    Int64
last_trade_id     Int64
transact_time     Datetime[us, UTC]    exchange time (spot archive in us since 2025)
is_buyer_maker    Boolean              as published (true -> the *seller* was aggressor)
aggressor_side    String               'buy' if not is_buyer_maker else 'sell'
is_best_match     Boolean              spot only (null for USD-M)
================  ===================  =============================================

The verified archive zip (cached under ``raw_archives/``) is the raw layer for trades.
Bars (``agg_trade_bars.*.<tf>``, derived layer) aggregate complete days into closed bars.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import polars as pl

from quantlab.common.datasets import StoredDataset
from quantlab.common.timeutils import ensure_utc, interval_delta, interval_ms
from quantlab.market.adapters.archive import ArchiveFile
from quantlab.market.candles import UTC_US, BatchStats, record_order_stats
from quantlab.market.collector import ErrorScope, FetchReport, MarketContext, read_tables
from quantlab.market.instruments import SOURCE_ARCHIVE, Instrument, check_timeframe
from quantlab.market.jobs import JobRecorder
from quantlab.market.parsing import (
    AGG_TRADE_COLUMNS,
    epoch_to_us,
    parse_bool,
    parse_float,
    parse_int,
)
from quantlab.market.quality import Check, assess_series, persist_report
from quantlab.market.series import append_series, publish_reference, write_frame

AGG_TRADES_SCHEMA_VERSION = "agg_trades/1"
AGG_TRADE_BARS_SCHEMA_VERSION = "agg_trade_bars/1"
BAR_VALUE_COLUMNS = (
    "agg_trade_count",
    "trade_count",
    "buy_volume",
    "sell_volume",
    "buy_quote",
    "sell_quote",
    "vwap",
    "trade_flow_imbalance",
)


def normalize_agg_trades(raw: pl.DataFrame) -> tuple[pl.DataFrame, BatchStats, int]:
    """Validate raw aggTrades strings. Returns (trades sorted by id, stats, id_gap_count)."""
    stats = BatchStats(rows_received=raw.height)
    df = raw.with_columns(
        _id=parse_int("agg_trade_id"),
        _p=parse_float("price"),
        _q=parse_float("quantity"),
        _f=parse_int("first_trade_id"),
        _l=parse_int("last_trade_id"),
        _t=parse_int("transact_time"),
        _m=parse_bool("is_buyer_maker"),
        _bm=parse_bool("is_best_match"),
    )
    reason = (
        pl.when(
            pl.any_horizontal(
                pl.col(c).is_null() for c in ("_id", "_p", "_q", "_f", "_l", "_t", "_m")
            )
        )
        .then(pl.lit("unparseable"))
        .when((pl.col("_p") <= 0) | (pl.col("_q") <= 0))
        .then(pl.lit("non_positive_price_or_quantity"))
        .when(pl.col("_f") > pl.col("_l"))
        .then(pl.lit("first_trade_id_after_last"))
        .otherwise(None)
    )
    df = df.with_columns(_err=reason)
    bad = df.filter(pl.col("_err").is_not_null())
    stats.malformed = bad.height
    if bad.height:
        counts = bad.group_by("_err").len().sort("_err")
        stats.malformed_by_reason = {
            str(r["_err"]): int(r["len"]) for r in counts.iter_rows(named=True)
        }
        stats.malformed_examples = [
            f"row{r['row_number']}: {r['_err']}" for r in bad.head(5).iter_rows(named=True)
        ]
    good = df.filter(pl.col("_err").is_null())
    record_order_stats(good["_id"], stats)
    trades = good.select(
        pl.col("_id").alias("agg_trade_id"),
        pl.col("_p").alias("price"),
        pl.col("_q").alias("quantity"),
        pl.col("_f").alias("first_trade_id"),
        pl.col("_l").alias("last_trade_id"),
        epoch_to_us(pl.col("_t")).cast(UTC_US).alias("transact_time"),
        pl.col("_m").alias("is_buyer_maker"),
        pl.when(pl.col("_m")).then(pl.lit("sell")).otherwise(pl.lit("buy")).alias("aggressor_side"),
        pl.col("_bm").alias("is_best_match"),
    )
    unique = trades.unique(subset=["agg_trade_id"], keep="first", maintain_order=True)
    stats.duplicates = trades.height - unique.height
    if stats.duplicates:
        stats.duplicate_conflicts = trades.unique(maintain_order=True).height - unique.height
    unique = unique.sort("agg_trade_id")
    stats.rows_valid = unique.height
    gaps = 0
    if unique.height > 1:
        gaps = int((unique["agg_trade_id"].diff().drop_nulls() > 1).sum())
    return unique, stats, gaps


def aggregate_trade_bars(trades: pl.DataFrame, timeframe: str) -> pl.DataFrame:
    """Aggregate trades into bars by ``transact_time`` (``[open, close)``).

    buy = taker buys (``is_buyer_maker`` false); ``trade_count`` counts underlying trades
    (``last - first + 1``); ``trade_flow_imbalance = (buy - sell) / (buy + sell)``.
    """
    step_us = interval_ms(timeframe) * 1000
    buy = ~pl.col("is_buyer_maker")
    quote = pl.col("price") * pl.col("quantity")
    return (
        trades.with_columns(
            open_time=(pl.col("transact_time").cast(pl.Int64) // step_us * step_us).cast(UTC_US)
        )
        .group_by("open_time")
        .agg(
            pl.len().cast(pl.Int64).alias("agg_trade_count"),
            (pl.col("last_trade_id") - pl.col("first_trade_id") + 1).sum().alias("trade_count"),
            pl.col("quantity").filter(buy).sum().alias("buy_volume"),
            pl.col("quantity").filter(~buy).sum().alias("sell_volume"),
            quote.filter(buy).sum().alias("buy_quote"),
            quote.filter(~buy).sum().alias("sell_quote"),
            (quote.sum() / pl.col("quantity").sum()).alias("vwap"),
        )
        .with_columns(
            close_time=pl.col("open_time") + pl.duration(milliseconds=interval_ms(timeframe)),
            trade_flow_imbalance=(pl.col("buy_volume") - pl.col("sell_volume"))
            / (pl.col("buy_volume") + pl.col("sell_volume")),
        )
        .select("open_time", "close_time", *BAR_VALUE_COLUMNS)
        .sort("open_time")
    )


@dataclass(frozen=True)
class AggTradeIngestResult:
    job_id: str
    days_ingested: list[str]
    days_missing: list[str]
    bars: StoredDataset | None
    quality_report_id: str
    quality_status: str
    details: dict[str, Any]


def ingest_agg_trades(
    ctx: MarketContext,
    instrument: Instrument,
    start: datetime,
    end: datetime,
    *,
    timeframe: str = "1h",
    force: bool = False,
) -> AggTradeIngestResult:
    """Ingest complete UTC days of aggTrades in ``[start, end)`` and update bar aggregates."""
    check_timeframe(timeframe)
    if interval_delta(timeframe) > timedelta(days=1):
        raise ValueError("bar timeframe must be <= 1d (bars are built per day partition)")
    conn, store = ctx.conn, ctx.store
    now = ctx.clock()
    s, e = ensure_utc(start), ensure_utc(end)
    days: list[date] = []
    d = s.date()
    while d < now.date() and datetime(d.year, d.month, d.day, tzinfo=s.tzinfo) < e:
        days.append(d)
        d += timedelta(days=1)
    job = JobRecorder(
        conn,
        job_type="market.ingest_agg_trades",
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
    stats = BatchStats()
    id_gaps = 0
    ingested: list[str] = []
    missing: list[str] = []
    failed: list[str] = []
    bars_parts: list[pl.DataFrame] = []
    parents: list[dict[str, Any]] = []
    for day in days:
        ds_id = instrument.dataset_id("agg_trades", day.isoformat())
        existing = store.get(conn, ds_id)
        if existing is not None and not force:
            trades = store.read(existing)
            bars_parts.append(aggregate_trade_bars(trades, timeframe))
            parents.append(existing.ref())
            continue
        spec = ArchiveFile(instrument.market_type, "aggTrades", "daily", instrument.symbol, day)
        fetched = ctx.archive.fetch(spec)
        if not fetched.ok:
            (missing if fetched.status == "not_found" else failed).append(
                f"{day}: {fetched.status} {fetched.error or ''}".strip()
            )
            continue
        rep = FetchReport(fetched=[fetched])
        tables = read_tables(ctx.archive, rep, AGG_TRADE_COLUMNS)
        if not tables:
            failed += rep.failed
            continue
        trades, st, gaps = normalize_agg_trades(tables[0][1].frame)
        stats.merge(st)
        id_gaps += gaps
        stored_day = write_frame(
            conn,
            store,
            dataset_id=ds_id,
            dataset_kind="agg_trades",
            layer="normalized",
            frame=trades,
            sort_by=["agg_trade_id"],
            schema_version=AGG_TRADES_SCHEMA_VERSION,
            time_column="transact_time",
            instrument=instrument,
            timeframe=None,
            source_id=SOURCE_ARCHIVE,
            metadata={
                "archive_url": fetched.url,
                "archive_sha256": fetched.sha256,
                "day": day.isoformat(),
            },
        ).stored
        assert stored_day is not None
        publish_reference(
            conn,
            stored_day,
            kind="agg_trades",
            instrument=instrument,
            timeframe=None,
            sources=[{"kind": "url", "ref": fetched.url, "content_hash": fetched.sha256}],
            producer="engine01.market.trades",
        )
        parents.append(stored_day.ref())
        bars_parts.append(aggregate_trade_bars(trades, timeframe))
        ingested.append(day.isoformat())
    bars_id = instrument.dataset_id("agg_trade_bars", timeframe)
    bars_ref = store.get(conn, bars_id)
    conflicts = 0
    if bars_parts:
        incoming = pl.concat(bars_parts)
        w = append_series(
            conn,
            store,
            dataset_id=bars_id,
            dataset_kind="agg_trade_bars",
            layer="derived",
            incoming=incoming,
            key="open_time",
            value_columns=BAR_VALUE_COLUMNS,
            schema_version=AGG_TRADE_BARS_SCHEMA_VERSION,
            time_column="open_time",
            instrument=instrument,
            timeframe=timeframe,
            source_id=SOURCE_ARCHIVE,
            parent_refs=parents[-200:],
            metadata={"aggressor": "buy = taker buy (is_buyer_maker false)"},
        )
        bars_ref, conflicts = w.stored, w.conflicts
    errors = scope.errors()
    frame = store.read(bars_ref) if bars_ref else pl.DataFrame(schema={"open_time": UTC_US})
    report = assess_series(
        frame,
        instrument=instrument,
        dataset_kind="agg_trade_bars",
        time_column="open_time",
        key=["open_time"],
        start=s,
        end=min(e, datetime(now.year, now.month, now.day, tzinfo=s.tzinfo)),
        now=now,
        step=interval_delta(timeframe),
        batch=stats,
        api_errors=errors,
        dataset=bars_ref,
        conflicts=conflicts,
        timeframe=timeframe,
        extra_checks=[
            Check(
                "agg_trade_id_gaps",
                "warn" if id_gaps else "pass",
                id_gaps,
                "breaks in consecutive agg_trade_id within a day (missing aggregated trades)",
            ),
            Check(
                "archive_days_unavailable",
                "warn" if (missing or failed) else "pass",
                len(missing) + len(failed),
                "daily aggTrades files not published / failed",
                (missing + failed)[:10],
            ),
        ],
    )
    report_id = persist_report(conn, report, instrument=instrument, job_id=job.job_id)
    if bars_ref is not None:
        publish_reference(
            conn,
            bars_ref,
            kind="agg_trade_bars",
            instrument=instrument,
            timeframe=timeframe,
            time_end_exclusive=frame["close_time"].max(),  # type: ignore[arg-type]
            quality_report_id=report_id,
            producer="engine01.market.trades",
        )
    job.record_api_errors(errors)
    details = {"batch": stats.as_dict(), "id_gaps": id_gaps, "missing": missing, "failed": failed}
    job.finish(
        "partial" if failed else "succeeded",
        rows_ingested=stats.rows_valid,
        result={**details, "days": ingested, "quality_report_id": report_id},
    )
    return AggTradeIngestResult(
        job.job_id, ingested, missing + failed, bars_ref, report_id, report.status, details
    )

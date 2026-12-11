"""``quantlab market ...`` commands (Engine 01)."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from quantlab.common.config import load_settings
from quantlab.common.datasets import DatasetStore
from quantlab.common.db import connect
from quantlab.common.timeutils import interval_delta, parse_utc, system_clock, to_iso_z
from quantlab.market.adapters.archive import BinanceArchiveClient
from quantlab.market.adapters.rest import BinanceFuturesRest, BinanceSpotRest, futures_rest_base_url
from quantlab.market.book_collector import capture_book_snapshot, ingest_book_depth
from quantlab.market.collector import (
    ARCHIVE_STALE_AFTER,
    MarketContext,
    backfill_candles,
    ingest_candles,
    resample_check,
)
from quantlab.market.derivatives import (
    build_derivatives_snapshot,
    ingest_derivative_klines,
    ingest_funding,
    ingest_open_interest,
)
from quantlab.market.features import ALL_FEATURES, register_features
from quantlab.market.instruments import SOURCE_ARCHIVE, Instrument, instrument
from quantlab.market.jobs import record_failed_job
from quantlab.market.loader import list_datasets, resolve_dataset
from quantlab.market.quality import assess_candles, assess_series, persist_report
from quantlab.market.snapshot import publish_market_snapshot
from quantlab.market.trades import ingest_agg_trades

Handler = Callable[[argparse.Namespace], int]


def parse_time(value: str) -> datetime:
    """``YYYY-MM-DD`` (UTC midnight) or ISO-8601 with offset."""
    if len(value) == 10:
        return datetime.fromisoformat(value).replace(tzinfo=UTC)
    return parse_utc(value)


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, default=str))


@contextmanager
def market_context() -> Iterator[MarketContext]:
    settings = load_settings()
    conn = connect(settings.database_url)
    fapi = futures_rest_base_url()
    ctx = MarketContext(
        conn=conn,
        store=DatasetStore(settings.data_dir),
        archive=BinanceArchiveClient(settings.data_dir),
        spot_rest=BinanceSpotRest(),
        futures_rest=BinanceFuturesRest(fapi) if fapi else None,
        clock=system_clock,
    )
    try:
        yield ctx
    finally:
        for c in ctx.http_clients():
            c.close()
        conn.close()


def _run(
    job_type: str, inst: Instrument, params: dict[str, Any], fn: Callable[[MarketContext], Any]
) -> int:
    with market_context() as ctx:
        try:
            out = fn(ctx)
            ctx.conn.commit()
        except Exception as exc:
            ctx.conn.rollback()
            job_id = record_failed_job(
                ctx.conn,
                job_type=job_type,
                source_id=SOURCE_ARCHIVE,
                instrument_id=inst.instrument_id,
                params={k: str(v) for k, v in params.items()},
                error=f"{type(exc).__name__}: {exc}",
            )
            ctx.conn.commit()
            print(f"failed (job {job_id}): {exc}")
            raise
    _print(out)
    return 0


def _summary(r: Any) -> dict[str, Any]:
    ds = getattr(r, "normalized", None) or getattr(r, "dataset", None) or getattr(r, "bars", None)
    return {
        "job_id": r.job_id,
        "status": getattr(r, "status", "succeeded"),
        "dataset": None if ds is None else f"{ds.dataset_id}@v{ds.dataset_version}",
        "rows": None if ds is None else ds.row_count,
        "new_version": getattr(r, "new_version", None),
        "rows_added": getattr(r, "rows_added", None),
        "missing_after": getattr(r, "missing_after", None),
        "quality": {"report_id": r.quality_report_id, "status": r.quality_status},
    }


def cmd_ingest_candles(a: argparse.Namespace) -> int:
    inst = instrument(a.market, a.symbol)
    end = parse_time(a.end) if a.end else system_clock()

    def go(ctx: MarketContext) -> Any:
        r = ingest_candles(
            ctx, inst, a.interval, parse_time(a.start), end, force=a.force, use_rest=not a.no_rest
        )
        return {**_summary(r), "details": r.details}

    return _run("market.ingest_candles", inst, vars(a), go)


def cmd_backfill(a: argparse.Namespace) -> int:
    inst = instrument(a.market, a.symbol)

    def go(ctx: MarketContext) -> Any:
        return [
            _summary(r) for r in backfill_candles(ctx, inst, a.interval, use_rest=not a.no_rest)
        ]

    return _run("market.backfill", inst, vars(a), go)


def cmd_ingest_derivatives(a: argparse.Namespace) -> int:

    inst = instrument("usdm_perp", a.symbol)
    start = parse_time(a.start)
    end = parse_time(a.end) if a.end else system_clock()
    kinds = [k.strip() for k in a.kinds.split(",") if k.strip()]

    def go(ctx: MarketContext) -> Any:
        out: dict[str, Any] = {}
        for k in kinds:
            if k == "funding":
                out[k] = _summary(ingest_funding(ctx, start, end, instrument=inst, force=a.force))
            elif k == "open_interest":
                out[k] = _summary(
                    ingest_open_interest(ctx, start, end, instrument=inst, force=a.force)
                )
            else:
                r = ingest_derivative_klines(
                    ctx, k, a.interval, start, end, instrument=inst, force=a.force
                )
                out[k] = _summary(r)
            ctx.conn.commit()  # commit per kind: long multi-kind runs keep finished work
        return out

    return _run("market.ingest_derivatives", inst, vars(a), go)


def cmd_ingest_agg_trades(a: argparse.Namespace) -> int:

    inst = instrument(a.market, a.symbol)

    def go(ctx: MarketContext) -> Any:
        r = ingest_agg_trades(
            ctx,
            inst,
            parse_time(a.start),
            parse_time(a.end),
            timeframe=a.interval,
            force=a.force,
        )
        return {**_summary(r), "days": r.days_ingested, "unavailable": r.days_missing}

    return _run("market.ingest_agg_trades", inst, vars(a), go)


def cmd_ingest_book_depth(a: argparse.Namespace) -> int:

    inst = instrument("usdm_perp", a.symbol)

    def go(ctx: MarketContext) -> Any:
        r = ingest_book_depth(ctx, inst, parse_time(a.start), parse_time(a.end), force=a.force)
        return {
            "job_id": r.job_id,
            "days": r.days_ingested,
            "unavailable": r.days_unavailable,
            "datasets": [
                f"{d.dataset_id}@v{d.dataset_version} ({d.row_count} rows)" for d in r.datasets
            ],
            "quality": {"report_id": r.quality_report_id, "status": r.quality_status},
        }

    return _run("market.ingest_book_depth", inst, vars(a), go)


def cmd_book_snapshot(a: argparse.Namespace) -> int:

    inst = instrument(a.market, a.symbol)

    def go(ctx: MarketContext) -> Any:
        cap = capture_book_snapshot(ctx, inst, limit=a.limit)
        s = cap.snapshot
        return {
            "snapshot_id": s.snapshot_id,
            "last_update_id": s.last_update_id,
            "receive_time": to_iso_z(cap.receive_time),
            "best_bid": s.bids[0] if s.bids else None,
            "best_ask": s.asks[0] if s.asks else None,
            "metrics": cap.metrics,
        }

    return _run("market.book_snapshot", inst, vars(a), go)


def cmd_quality_report(a: argparse.Namespace) -> int:
    inst = instrument(a.market, a.symbol)

    def go(ctx: MarketContext) -> Any:
        now = ctx.clock()
        if a.kind == "candles":
            ref = resolve_dataset(ctx.conn, ctx.store, "candles", inst.instrument_id, a.interval)
            frame = ctx.store.read(ref)
            start = parse_time(a.start) if a.start else frame["open_time"].min()
            end = parse_time(a.end) if a.end else frame["close_time"].max()
            step = interval_delta(a.interval)

            rep = assess_candles(
                frame,
                instrument=inst,
                timeframe=a.interval,
                start=start,  # type: ignore[arg-type]
                end=end,  # type: ignore[arg-type]
                now=now,
                stale_after=2 * step if inst.market_type == "spot" else ARCHIVE_STALE_AFTER + step,
                dataset=ref,
                resample_mismatches=resample_check(
                    ctx.conn, ctx.store, instrument=inst, timeframe=a.interval, native=frame
                ),
            )
        else:
            time_col = {"funding_rates": "funding_time", "open_interest": "observed_at"}[a.kind]
            step = {"funding_rates": timedelta(hours=8), "open_interest": timedelta(minutes=5)}[
                a.kind
            ]
            ref = resolve_dataset(ctx.conn, ctx.store, a.kind, inst.instrument_id)
            frame = ctx.store.read(ref)
            start = parse_time(a.start) if a.start else frame[time_col].min()
            end = parse_time(a.end) if a.end else frame[time_col].max() + step  # type: ignore[operator]
            rep = assess_series(
                frame,
                instrument=inst,
                dataset_kind=a.kind,
                time_column=time_col,
                key=[time_col],
                start=start,  # type: ignore[arg-type]
                end=end,  # type: ignore[arg-type]
                now=now,
                step=step,
                value_column="open_interest_base" if a.kind == "open_interest" else None,
                stale_after=ARCHIVE_STALE_AFTER
                + (timedelta(days=31) if a.kind == "funding_rates" else step),
                dataset=ref,
                timeframe="5m" if a.kind == "open_interest" else None,
            )
        report_id = persist_report(ctx.conn, rep, instrument=inst)
        p = rep.model_dump(mode="json")
        return {
            "report_id": report_id,
            "status": p["status"],
            "dataset": p["dataset"],
            "time_range": p["time_range"],
            "expected_rows": p["expected_rows"],
            "observed_rows": p["observed_rows"],
            "missing": p["missing_count"],
            "gaps": p["gaps"][:20],
            "checks": {
                c["check"]: [c["status"], c["observed_count"], c["details"]] for c in p["checks"]
            },
        }

    return _run("market.quality_report", inst, vars(a), go)


def cmd_snapshot(a: argparse.Namespace) -> int:
    inst = instrument(a.market, a.symbol)

    def go(ctx: MarketContext) -> Any:
        book, observed = None, None
        if a.with_book:
            cap = capture_book_snapshot(ctx, inst, limit=a.book_limit)
            book, observed = cap.metrics, cap.receive_time
        snap = publish_market_snapshot(
            ctx.conn,
            ctx.store,
            inst,
            a.interval,
            now=ctx.clock(),
            book=book,
            book_observed_at=observed,
        )
        p = snap.model_dump(mode="json")
        return {
            "snapshot_id": p["snapshot_id"],
            "as_of": p["as_of"],
            "close_price": p["close_price"],
            "data_quality_status": p["data_quality_status"],
            "quality_report_id": p["quality_report_id"],
            "metrics": {m["name"]: [m["value"], m["unit"], m["status"]] for m in p["metrics"]},
        }

    return _run("market.snapshot", inst, vars(a), go)


def cmd_derivatives_snapshot(a: argparse.Namespace) -> int:

    perp = instrument("usdm_perp", a.symbol)

    def go(ctx: MarketContext) -> Any:
        as_of = parse_time(a.as_of) if a.as_of else None
        snap = build_derivatives_snapshot(
            ctx.conn,
            ctx.store,
            perp=perp,
            spot=instrument("spot", a.symbol),
            timeframe=a.interval,
            as_of=as_of,
        )
        return snap.model_dump(mode="json")

    return _run("market.derivatives_snapshot", perp, vars(a), go)


def cmd_register_features(a: argparse.Namespace) -> int:

    with market_context() as ctx:
        added = register_features(ctx.conn)
        ctx.conn.commit()
    _print({"registered": added, "total": len(ALL_FEATURES)})
    return 0


def cmd_datasets(a: argparse.Namespace) -> int:

    with connect(load_settings().database_url) as conn:
        df = list_datasets(conn, a.prefix)
    for row in df.iter_rows(named=True) if df.height else []:
        print(
            f"{row['dataset_id']:<55} v{row['dataset_version']:<3} {row['layer']:<10} "
            f"rows={row['row_count']:<8} {row['time_start']} .. {row['time_end']}"
        )
    return 0


def _common(p: argparse.ArgumentParser, market: bool = True, interval: bool = True) -> None:
    if market:
        p.add_argument("--market", choices=["spot", "usdm_perp"], required=True)
    p.add_argument("--symbol", default="BTCUSDT")
    if interval:
        p.add_argument("--interval", default="1h", choices=["1m", "5m", "15m", "1h", "4h", "1d"])


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    market = subparsers.add_parser("market", help="Engine 01 - market data ingestion and metrics")
    sub = market.add_subparsers(dest="market_command", required=True)
    # Live-collector compaction lives in quantlab.market.live (separate module owner).
    from quantlab.market.live.cli import register as register_live

    register_live(sub)

    p = sub.add_parser("ingest-candles", help="ingest closed candles (archive first, REST recent)")
    _common(p)
    p.add_argument("--start", required=True)
    p.add_argument("--end", help="exclusive; default now (capped at the last closed candle)")
    p.add_argument("--force", action="store_true", help="re-read sources for the whole range")
    p.add_argument("--no-rest", action="store_true", help="archive only")
    p.set_defaults(func=cmd_ingest_candles)

    p = sub.add_parser("backfill", help="detect gaps in stored candles and fill them")
    _common(p)
    p.add_argument("--no-rest", action="store_true")
    p.set_defaults(func=cmd_backfill)

    p = sub.add_parser(
        "ingest-derivatives", help="funding, open interest, mark/index/premium klines"
    )
    _common(p, market=False)
    p.add_argument("--start", required=True)
    p.add_argument("--end")
    p.add_argument(
        "--kinds",
        default="funding,open_interest,mark_price,index_price,premium_index",
        help="comma list of funding,open_interest,mark_price,index_price,premium_index",
    )
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_ingest_derivatives)

    p = sub.add_parser("ingest-agg-trades", help="daily aggTrades archives + bar aggregates")
    _common(p)
    p.add_argument("--start", required=True)
    p.add_argument("--end", required=True)
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_ingest_agg_trades)

    p = sub.add_parser("ingest-book-depth", help="USD-M bookDepth daily archives")
    _common(p, market=False, interval=False)
    p.add_argument("--start", required=True)
    p.add_argument("--end", required=True)
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_ingest_book_depth)

    p = sub.add_parser("book-snapshot", help="REST depth snapshot -> OrderBookSnapshot")
    _common(p, interval=False)
    p.add_argument("--limit", type=int, default=100)
    p.set_defaults(func=cmd_book_snapshot)

    p = sub.add_parser("quality-report", help="run the data quality monitor on a stored dataset")
    _common(p)
    p.add_argument(
        "--kind", default="candles", choices=["candles", "funding_rates", "open_interest"]
    )
    p.add_argument("--start")
    p.add_argument("--end")
    p.set_defaults(func=cmd_quality_report)

    p = sub.add_parser("snapshot", help="publish MarketSnapshot for the last closed candle")
    _common(p)
    p.add_argument("--with-book", action="store_true", help="add REST order book metrics")
    p.add_argument("--book-limit", type=int, default=500)
    p.set_defaults(func=cmd_snapshot)

    p = sub.add_parser("derivatives-snapshot", help="publish DerivativesSnapshot")
    _common(p, market=False)
    p.add_argument("--as-of")
    p.set_defaults(func=cmd_derivatives_snapshot)

    p = sub.add_parser("register-features", help="register metric FeatureDefinitions")
    p.set_defaults(func=cmd_register_features)

    p = sub.add_parser("datasets", help="list registered market datasets")
    p.add_argument("--prefix", default="")
    p.set_defaults(func=cmd_datasets)

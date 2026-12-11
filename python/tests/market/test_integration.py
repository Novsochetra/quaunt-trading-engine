"""Engine 01 integration tests against the isolated temp PostgreSQL DB and recorded fixtures."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import polars as pl
import psycopg
import pytest

from quantlab.cli import build_parser
from quantlab.common import contract_store
from quantlab.contracts.generated.data_quality_report_schema import DataQualityReport
from quantlab.contracts.generated.derivatives_snapshot_schema import DerivativesSnapshot
from quantlab.contracts.generated.market_data_reference_schema import MarketDataReference
from quantlab.contracts.generated.order_book_snapshot_schema import OrderBookSnapshot
from quantlab.market.adapters.archive import read_zip_csv, zip_single_csv
from quantlab.market.book_collector import capture_book_snapshot, ingest_book_depth
from quantlab.market.collector import backfill_candles, detect_gaps, ingest_candles
from quantlab.market.derivatives import (
    build_derivatives_snapshot,
    ingest_derivative_klines,
    ingest_funding,
    ingest_open_interest,
)
from quantlab.market.features import (
    ALL_FEATURES,
    FeatureSpec,
    FeatureVersionConflictError,
    register_features,
)
from quantlab.market.instruments import PERP_BTCUSDT, SPOT_BTCUSDT
from quantlab.market.loader import (
    DatasetNotFoundError,
    align_asof,
    load_agg_trade_bars,
    load_basis,
    load_candles,
    load_derivative_klines,
    load_funding,
    load_metrics,
    load_open_interest,
    resolve_dataset,
)
from quantlab.market.series import reference_id_for
from quantlab.market.snapshot import publish_market_snapshot
from quantlab.market.trades import ingest_agg_trades

from .conftest import ARCHIVE, REST, ArchiveServer, SpotRestServer, load_json, make_ctx

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 11, 10, 21, 35, tzinfo=UTC)
D9 = datetime(2026, 12, 9, tzinfo=UTC)
D10 = datetime(2026, 12, 10, tzinfo=UTC)
Conn = psycopg.Connection[Any]


def count(db: Conn, sql: str, *args: Any) -> int:
    row = db.execute(sql, args).fetchone()
    assert row is not None
    return int(next(iter(row.values())))


def test_candle_ingestion_is_idempotent_and_layers_are_separate(db: Conn, tmp_path: Path) -> None:
    server = ArchiveServer()
    ctx = make_ctx(db, tmp_path, NOW, archive=server)
    r1 = ingest_candles(ctx, SPOT_BTCUSDT, "1h", D9, D10)
    assert r1.status == "succeeded" and r1.rows_added == 24 and r1.new_version
    assert r1.normalized is not None and r1.normalized.dataset_version == 1
    assert r1.missing_before == 24 and r1.missing_after == 0
    n_requests = len(server.requests)

    r2 = ingest_candles(ctx, SPOT_BTCUSDT, "1h", D9, D10)
    assert not r2.new_version and r2.rows_added == 0 and r2.normalized == r1.normalized
    assert len(server.requests) == n_requests  # nothing missing -> nothing fetched
    r3 = ingest_candles(ctx, SPOT_BTCUSDT, "1h", D9, D10, force=True)  # re-read sources
    assert not r3.new_version and r3.normalized == r1.normalized and r3.raw == r1.raw
    assert len(server.requests) == n_requests  # verified cache reused

    assert (
        count(
            db,
            "SELECT count(*) FROM dataset_versions WHERE dataset_id=%s",
            "candles.binance.spot.BTCUSDT.1h",
        )
        == 1
    )
    assert (
        count(
            db,
            "SELECT count(*) FROM dataset_versions WHERE dataset_id=%s",
            "raw_klines.binance.spot.BTCUSDT.1h",
        )
        == 1
    )
    jobs = db.execute(
        "SELECT status, rows_ingested FROM ingestion_jobs WHERE job_type='market.ingest_candles'"
    ).fetchall()
    assert [j["status"] for j in jobs] == ["succeeded"] * 3
    assert sorted(j["rows_ingested"] for j in jobs) == [0, 0, 24]
    assert count(db, "SELECT count(*) FROM data_quality_reports WHERE dataset_kind='candles'") == 3

    # raw (exact strings) and normalized (typed) are separate datasets/layers
    raw = ctx.store.read(r1.raw)  # type: ignore[arg-type]
    norm = ctx.store.read(r1.normalized)
    assert r1.raw is not None and r1.raw.layer == "raw" and r1.normalized.layer == "normalized"
    assert raw.schema["open"] == pl.String and norm.schema["open"] == pl.Float64
    assert (
        raw["source_sha256"][0]
        == "935f2087cb58e3753f36aa89d239e1b015bcf15ade86d6a7ea157ca1fb0bdae2"
    )
    parents = db.execute(
        "SELECT parent_refs FROM dataset_versions WHERE dataset_id=%s",
        ("candles.binance.spot.BTCUSDT.1h",),
    ).fetchone()
    assert (
        parents is not None
        and parents["parent_refs"][0]["dataset_id"] == "raw_klines.binance.spot.BTCUSDT.1h"
    )

    ref = contract_store.get(db, MarketDataReference, reference_id_for(r1.normalized))
    assert ref is not None and ref.row_count == 24 and ref.layer == "normalized"
    assert ref.time_range.end == D10  # exclusive end = last close_time
    q = contract_store.get(db, DataQualityReport, r1.quality_report_id)
    assert q is not None and q.status == "pass" and q.missing_count == 0


def test_gap_detection_and_backfill(db: Conn, tmp_path: Path) -> None:
    ctx = make_ctx(db, tmp_path, NOW)
    ingest_candles(ctx, SPOT_BTCUSDT, "1h", D9, D9 + timedelta(hours=10))
    r = ingest_candles(ctx, SPOT_BTCUSDT, "1h", D9 + timedelta(hours=14), D10)
    assert r.normalized is not None and r.normalized.row_count == 20
    _, gaps = detect_gaps(db, ctx.store, SPOT_BTCUSDT, "1h")
    assert gaps == [(D9 + timedelta(hours=10), D9 + timedelta(hours=14))]
    filled = backfill_candles(ctx, SPOT_BTCUSDT, "1h", use_rest=False)
    assert len(filled) == 1 and filled[0].rows_added == 4 and filled[0].missing_after == 0
    assert detect_gaps(db, ctx.store, SPOT_BTCUSDT, "1h")[1] == []
    final = load_candles(db, ctx.store, SPOT_BTCUSDT.instrument_id, "1h")
    assert final.height == 24 and final["open_time"].is_sorted()


def test_unfillable_gap_is_reported_never_filled(db: Conn, tmp_path: Path) -> None:
    ctx = make_ctx(db, tmp_path, NOW)  # 2026-12-08 is not in the archive fixture -> 404
    r = ingest_candles(ctx, SPOT_BTCUSDT, "1h", D9 - timedelta(days=1), D10)
    assert r.status == "succeeded" and r.missing_after == 24
    assert r.details["fetch"]["files_not_found"]
    q = contract_store.get(db, DataQualityReport, r.quality_report_id)
    assert q is not None and q.status == "fail" and q.missing_count == 24
    assert [(g.start, g.end) for g in q.gaps] == [(D9 - timedelta(days=1), D9)]
    assert load_candles(db, ctx.store, SPOT_BTCUSDT.instrument_id, "1h").height == 24


def test_checksum_mismatch_marks_job_partial(db: Conn, tmp_path: Path, spot_day_1h: bytes) -> None:
    path = "data/spot/daily/klines/BTCUSDT/1h/BTCUSDT-1h-2026-12-09.zip"
    ctx = make_ctx(db, tmp_path, NOW, archive=ArchiveServer({path: spot_day_1h[:-1] + b"x"}))
    r = ingest_candles(ctx, SPOT_BTCUSDT, "1h", D9, D10)
    assert r.status == "partial" and r.normalized is None and r.missing_after == 24
    assert "checksum_mismatch" in r.details["fetch"]["files_failed"][0]
    job = db.execute("SELECT status FROM ingestion_jobs WHERE job_id=%s", (r.job_id,)).fetchone()
    assert job is not None and job["status"] == "partial"


def test_recent_candles_from_spot_rest_closed_only(db: Conn, tmp_path: Path) -> None:
    rest = SpotRestServer()
    ctx = make_ctx(db, tmp_path, NOW, spot=rest)
    r = ingest_candles(ctx, SPOT_BTCUSDT, "1h", datetime(2026, 12, 11, 6, tzinfo=UTC), NOW)
    assert r.rows_added == 4 and r.missing_after == 0
    c = load_candles(db, ctx.store, SPOT_BTCUSDT.instrument_id, "1h")
    assert c["source"].unique().to_list() == ["binance_spot_rest"]
    assert c["close_time"].max() == datetime(2026, 12, 11, 10, tzinfo=UTC) <= NOW
    server_ms = load_json(REST / "spot_time.json")["serverTime"]
    assert r.details["clock_drift_ms"] == abs(server_ms - int(NOW.timestamp() * 1000))
    assert r.details["rest_requests"] == 1
    q = contract_store.get(db, DataQualityReport, r.quality_report_id)
    assert q is not None and not q.stale  # last close 10:00, now 10:21


def test_api_errors_are_persisted(db: Conn, tmp_path: Path) -> None:
    ctx = make_ctx(db, tmp_path, NOW)
    ctx.archive.http.max_retries = 0

    def boom(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="internal")

    ctx.archive.http.transport = httpx.MockTransport(boom)
    ctx.archive.http.close()
    r = ingest_candles(ctx, SPOT_BTCUSDT, "1h", D9, D10)
    assert r.status == "partial" and r.details["api_errors"] >= 1
    assert count(db, "SELECT count(*) FROM market_api_errors WHERE job_id=%s", r.job_id) >= 1
    q = contract_store.get(db, DataQualityReport, r.quality_report_id)
    assert q is not None and any(c.check == "api_errors" and c.status == "warn" for c in q.checks)


def test_4h_ingested_natively_and_verified_against_1h(db: Conn, tmp_path: Path) -> None:
    ctx = make_ctx(db, tmp_path, NOW)
    for market in (SPOT_BTCUSDT, PERP_BTCUSDT):
        ingest_candles(ctx, market, "1h", D9, D10)
        r = ingest_candles(ctx, market, "4h", D9, D10)
        assert r.rows_added == 6 and r.details["resample_mismatches"] == 0
        q = contract_store.get(db, DataQualityReport, r.quality_report_id)
        assert q is not None
        assert {c.check: c.status for c in q.checks}["resample_consistency"] == "pass"


def test_derivatives_ingestion_and_snapshot(db: Conn, tmp_path: Path) -> None:
    ctx = make_ctx(db, tmp_path, NOW)
    ingest_candles(ctx, PERP_BTCUSDT, "1h", D9, D10)
    ingest_candles(ctx, SPOT_BTCUSDT, "1h", D9, D10)
    oi = ingest_open_interest(ctx, D9, D10)
    assert oi.rows_added == 288 and oi.details["batch"]["out_of_order"] > 0
    assert oi.quality_status == "pass"
    assert not ingest_open_interest(ctx, D9, D10).new_version  # idempotent
    mark = ingest_derivative_klines(ctx, "mark_price", "1h", D9, D10)
    prem = ingest_derivative_klines(ctx, "premium_index", "1h", D9, D10)
    assert mark.rows_added == 24 and prem.rows_added == 24
    assert prem.quality_status == "pass"  # negative premium values are valid
    p = load_derivative_klines(db, ctx.store, "premium_index", "1h")
    assert (p["low"] < 0).any()

    snap = build_derivatives_snapshot(db, ctx.store)
    s = snap.model_dump(mode="json")
    assert s["as_of"] == "2026-12-10T00:00:00Z"
    assert (
        s["open_interest"]["status"] == "observed"
        and s["open_interest"]["observed_at"] == "2026-12-09T23:55:00Z"
    )
    assert (
        s["basis_bps"]["status"] == "derived"
        and s["basis_bps"]["spot_reference_time"] == "2026-12-10T00:00:00Z"
    )
    assert s["funding_rate"] == {"value": None, "funding_time": None, "status": "unavailable"}
    assert s["liquidations"]["status"] == "unavailable" and s["liquidations"]["long_quote"] is None
    assert s["index_price"] is None and s["mark_price"] is not None
    again = build_derivatives_snapshot(db, ctx.store)
    assert again.snapshot_id == snap.snapshot_id
    assert contract_store.get(db, DerivativesSnapshot, snap.snapshot_id) is not None

    # loader: point-in-time alignment of OI onto perp bar closes
    bars = load_candles(db, ctx.store, PERP_BTCUSDT.instrument_id, "1h")
    oi_frame = load_open_interest(db, ctx.store)
    aligned = align_asof(bars, oi_frame, obs_time="observed_at", columns=["open_interest_base"])
    assert (aligned["observed_at"] <= aligned["close_time"]).all()
    assert aligned["observed_at"][0] == datetime(2026, 12, 9, 1, tzinfo=UTC)
    basis = load_basis(db, ctx.store, "1h")
    assert basis.height == 24 and basis["basis_bps"].abs().max() < 100  # type: ignore[operator]


def test_funding_ingestion_monthly_archive(db: Conn, tmp_path: Path) -> None:
    ctx = make_ctx(db, tmp_path, datetime(2023, 2, 15, tzinfo=UTC))
    r = ingest_funding(ctx, datetime(2023, 1, 1, tzinfo=UTC), datetime(2023, 2, 15, tzinfo=UTC))
    assert r.rows_added == 93 and r.quality_status == "pass"
    assert r.details["assessed_until"].startswith("2023-02-01")  # monthly publication horizon
    f = load_funding(db, ctx.store)
    assert f.height == 93 and f["funding_time"].is_sorted()
    # point-in-time on calc_time: the 08:00 funding is not known one second before 08:00
    assert (
        load_funding(db, ctx.store, as_of=datetime(2023, 1, 1, 7, 59, 59, tzinfo=UTC)).height == 1
    )
    assert load_funding(db, ctx.store, as_of=datetime(2023, 1, 1, 8, 0, 1, tzinfo=UTC)).height == 2
    calc_8h = f["calc_time"][1]
    before = build_derivatives_snapshot(
        db, ctx.store, as_of=calc_8h - timedelta(microseconds=1), publish=False
    )
    at = build_derivatives_snapshot(db, ctx.store, as_of=calc_8h, publish=False)
    assert before.model_dump(mode="json")["funding_rate"]["funding_time"] == "2023-01-01T00:00:00Z"
    assert at.model_dump(mode="json")["funding_rate"]["funding_time"] == "2023-01-01T08:00:00Z"
    assert not ingest_funding(
        ctx, datetime(2023, 1, 1, tzinfo=UTC), datetime(2023, 2, 1, tzinfo=UTC)
    ).new_version


def test_market_snapshot_and_metrics_dataset(db: Conn, tmp_path: Path) -> None:
    ctx = make_ctx(db, tmp_path, NOW)
    ingest_candles(ctx, SPOT_BTCUSDT, "1h", D9, D10)
    snap = publish_market_snapshot(db, ctx.store, SPOT_BTCUSDT, "1h", now=NOW)
    p = snap.model_dump(mode="json")
    assert (
        p["as_of"] == "2026-12-10T00:00:00Z"
        and p["last_candle_open_time"] == "2026-12-09T23:00:00Z"
    )
    m = {x["name"]: x for x in p["metrics"]}
    assert m["return_1"]["status"] == "derived" and m["return_1"]["feature_ref"] == "return_1@1"
    assert (
        m["realized_vol_720"]["status"] == "unavailable" and m["realized_vol_720"]["value"] is None
    )
    assert m["spread_bps"]["status"] == "unavailable"
    assert p["data_quality_status"] == "degraded"  # feed is stale at NOW (last close 12-10)
    assert len(p["source_datasets"]) == 2
    again = publish_market_snapshot(db, ctx.store, SPOT_BTCUSDT, "1h", now=NOW)
    assert again.snapshot_id == snap.snapshot_id
    mref = resolve_dataset(db, ctx.store, "market_metrics", SPOT_BTCUSDT.instrument_id, "1h")
    assert mref.layer == "derived"
    loaded = load_metrics(db, ctx.store, SPOT_BTCUSDT.instrument_id, "1h")
    assert loaded.equals(ctx.store.read(mref))


def test_feature_registration_idempotent_and_version_guard(db: Conn) -> None:
    added = register_features(db)
    assert len(added) == len(ALL_FEATURES)
    assert register_features(db) == []
    assert count(db, "SELECT count(*) FROM feature_definitions WHERE name='realized_vol_24'") == 1
    changed = FeatureSpec("realized_vol_24", 1, "x", "different formula", ("close",), "ratio", 25)
    with pytest.raises(FeatureVersionConflictError):
        register_features(db, (changed,))


def test_loader_windows_versions_and_errors(db: Conn, tmp_path: Path) -> None:
    ctx = make_ctx(db, tmp_path, NOW)
    ingest_candles(ctx, SPOT_BTCUSDT, "1h", D9, D9 + timedelta(hours=12))
    ingest_candles(ctx, SPOT_BTCUSDT, "1h", D9 + timedelta(hours=12), D10)
    iid = SPOT_BTCUSDT.instrument_id
    assert load_candles(db, ctx.store, iid, "1h").height == 24
    assert load_candles(db, ctx.store, iid, "1h", version=1).height == 12  # pinned version
    w = load_candles(db, ctx.store, iid, "1h", D9 + timedelta(hours=2), D9 + timedelta(hours=5))
    assert w["open_time"].to_list() == [D9 + timedelta(hours=h) for h in (2, 3, 4)]
    pit = load_candles(db, ctx.store, iid, "1h", as_of=D9 + timedelta(hours=5, minutes=30))
    assert pit["close_time"].max() == D9 + timedelta(hours=5)  # 05:00 candle not yet closed
    with pytest.raises(DatasetNotFoundError):
        load_candles(db, ctx.store, iid, "4h")


def test_cli_parser_registers_market_commands() -> None:
    p = build_parser()
    a = p.parse_args(
        [
            "market",
            "ingest-candles",
            "--market",
            "spot",
            "--interval",
            "4h",
            "--start",
            "2023-01-01",
        ]
    )
    assert a.func.__name__ == "cmd_ingest_candles" and a.interval == "4h"
    for cmd in (
        "backfill",
        "quality-report",
        "snapshot",
        "ingest-derivatives",
        "register-features",
    ):
        extra = ["--market", "spot"] if cmd in ("backfill", "quality-report", "snapshot") else []
        extra += ["--start", "2023-01-01"] if cmd == "ingest-derivatives" else []
        assert p.parse_args(["market", cmd, *extra]).func is not None


def _archive_zip(path: str, csv_name: str, content: bytes) -> dict[str, bytes]:
    """Serve real (truncated) CSV bytes as an archive zip plus a matching CHECKSUM file."""
    blob = zip_single_csv(csv_name, content)
    digest = hashlib.sha256(blob).hexdigest()
    return {path: blob, path + ".CHECKSUM": f"{digest}  {path.rsplit('/', 1)[-1]}\n".encode()}


def test_agg_trades_day_partition_and_bars(db: Conn, tmp_path: Path) -> None:
    path = "data/spot/daily/aggTrades/BTCUSDT/BTCUSDT-aggTrades-2026-12-09.zip"
    csv = (ARCHIVE / "spot_aggTrades_BTCUSDT-2026-12-09_first150.csv").read_bytes()
    ctx = make_ctx(db, tmp_path, NOW, archive=ArchiveServer(_archive_zip(path, "x.csv", csv)))
    r = ingest_agg_trades(ctx, SPOT_BTCUSDT, D9 - timedelta(days=1), D10, timeframe="1h")
    assert r.days_ingested == ["2026-12-09"] and r.days_missing == ["2026-12-08: not_found"]
    assert r.bars is not None and r.bars.layer == "derived"
    day = resolve_dataset(db, ctx.store, "agg_trades", SPOT_BTCUSDT.instrument_id, "2026-12-09")
    assert day.row_count == 150
    bars = load_agg_trade_bars(db, ctx.store, SPOT_BTCUSDT.instrument_id, "1h")
    assert bars.height == 1 and bars["trade_count"].sum() >= 150
    again = ingest_agg_trades(ctx, SPOT_BTCUSDT, D9, D10, timeframe="1h")
    assert again.bars == r.bars  # idempotent


def test_book_depth_archive_and_rest_book_snapshot(db: Conn, tmp_path: Path) -> None:
    path = "data/futures/um/daily/bookDepth/BTCUSDT/BTCUSDT-bookDepth-2026-12-09.zip"
    csv = (ARCHIVE / "futures_um_bookDepth_BTCUSDT-2026-12-09_first120.csv").read_bytes()
    ctx = make_ctx(
        db,
        tmp_path,
        NOW,
        archive=ArchiveServer(_archive_zip(path, "x.csv", csv)),
        spot=SpotRestServer(),
    )
    r = ingest_book_depth(ctx, PERP_BTCUSDT, D9, D10)
    assert r.days_ingested == ["2026-12-09"] and len(r.datasets) == 1
    assert r.datasets[0].row_count == 120
    with pytest.raises(ValueError, match="USD-M"):
        ingest_book_depth(ctx, SPOT_BTCUSDT, D9, D10)

    cap = capture_book_snapshot(ctx, SPOT_BTCUSDT, limit=20)
    s = cap.snapshot.model_dump(mode="json")
    assert s["sequence_status"] == "in_sync" and len(s["bids"]) == 20
    assert cap.metrics["spread_bps"] is not None and cap.metrics["spread_bps"] >= 0
    assert contract_store.get(db, OrderBookSnapshot, cap.snapshot.snapshot_id) is not None
    with pytest.raises(RuntimeError, match="no REST adapter"):
        capture_book_snapshot(ctx, PERP_BTCUSDT)  # fapi is geo-blocked; no adapter configured


def test_day_missing_from_monthly_archive_is_fetched_as_daily(db: Conn, tmp_path: Path) -> None:
    # Real observation: USD-M monthly markPriceKlines 2023-02 lacks 2023-02-24, the daily file has it.
    # Reproduced with the real 2026-12-09 daily file and a monthly file holding only its header row.
    daily = ARCHIVE / "futures/um/daily/markPriceKlines/BTCUSDT/1h/BTCUSDT-1h-2026-12-09.zip"
    header = read_zip_csv(daily).splitlines(keepends=True)[0]
    monthly = "data/futures/um/monthly/markPriceKlines/BTCUSDT/1h/BTCUSDT-1h-2026-12.zip"
    server = ArchiveServer(_archive_zip(monthly, "BTCUSDT-1h-2026-12.csv", header))
    ctx = make_ctx(db, tmp_path, datetime(2027, 1, 5, tzinfo=UTC), archive=server)
    r = ingest_derivative_klines(ctx, "mark_price", "1h", D9, D10)
    assert r.rows_added == 24 and r.details["fetch"]["daily_fallback_days"] == ["2026-12-09"]
    assert monthly in server.requests

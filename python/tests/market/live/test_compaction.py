"""compact_day on a collector output tree built from REAL recorded payloads plus SYNTHETIC
duplicates / malformed lines / delays / reconnect events (see conftest)."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest

from quantlab.common.contract_store import get as get_record
from quantlab.common.datasets import DatasetStore
from quantlab.common.timeutils import from_ms, to_iso_z
from quantlab.contracts.generated.data_quality_report_schema import DataQualityReport
from quantlab.market.live import CompactionOptions, compact_day

from .conftest import (
    collector_event,
    envelope,
    raw_line,
    real_frames,
    real_snapshot,
    write_partition,
)

pytestmark = pytest.mark.integration


def _book_snapshot(
    receive_ms: int, last_update_id: int, status: str, levels: int = 5
) -> dict[str, Any]:
    snap = real_snapshot()
    gap = status == "gap_detected"

    return {
        "schema_version": "1.0.0",
        "snapshot_id": f"obs.binance.spot.BTCUSDT.{last_update_id}.{'gap' + str(receive_ms) if gap else status}",
        "instrument": {
            "symbol": "BTCUSDT",
            "base_asset": "BTC",
            "quote_asset": "USDT",
            "venue": "binance",
            "market_type": "spot",
        },
        "exchange_time": None,
        "receive_time": to_iso_z(from_ms(receive_ms)),
        "last_update_id": last_update_id,
        "depth_limit": levels,
        "bids": [] if gap else snap["bids"][:levels],
        "asks": [] if gap else snap["asks"][:levels],
        "sequence_status": status,
        "sampling_interval_ms": 1000,
        "provenance": {
            "producer": "engine01.market.live_collector",
            "producer_version": "0.1.0",
            "code_commit": None,
            "created_at": to_iso_z(from_ms(receive_ms)),
            "sources": [],
            "notes": None,
        },
    }


def build_tree(root: Path) -> dict[str, Any]:
    raw, book = root / "raw", root / "book_snapshots"
    frames = real_frames()
    by_stream: dict[str, list[tuple[int, str]]] = {}
    for f in frames:
        by_stream.setdefault(f["stream"], []).append(envelope(f))
    trades = by_stream["btcusdt@aggTrade"]
    # SYNTHETIC: drop trade #5 (missing id), replay trades #2-#3 (duplicates), one malformed line,
    # one payload with a non-decimal price, one torn last line.
    dropped = json.loads(trades[5][1])["payload"]["a"]
    trade_lines = [line for i, (_, line) in enumerate(trades) if i != 5]
    trade_lines += [trades[2][1], trades[3][1], "{broken json"]
    bad = json.loads(trades[0][1])
    bad["payload"]["p"] = 47000.5
    trade_lines.append(json.dumps(bad))
    p = write_partition(raw, "btcusdt@aggTrade", trades[0][0], trade_lines)
    with p.open("a") as fh:
        fh.write('{"receive_time":"2026-12-11T10:0')
    for stream in ("btcusdt@kline_1m", "btcusdt@kline_1h", "btcusdt@kline_4h"):
        lines = [line for _, line in by_stream[stream]]
        write_partition(
            raw, stream, by_stream[stream][0][0], [*lines, lines[-1]]
        )  # replayed last update
    depth = by_stream["btcusdt@depth@100ms"]
    write_partition(raw, "btcusdt@depth@100ms", depth[0][0], [line for _, line in depth])
    t0 = trades[0][0]
    first_receive = min(r for lines in by_stream.values() for r, _ in lines)
    # SYNTHETIC collector events: a 1.5 s disconnect + book resync inside the hour
    events = [
        collector_event(first_receive, "session_start", symbol="BTCUSDT"),
        collector_event(t0 + 10_000, "ws_disconnected", code=4002, reason="idle timeout"),
        collector_event(t0 + 10_001, "book_invalidated"),
        collector_event(t0 + 11_500, "ws_connected"),
        collector_event(t0 + 12_000, "book_synced", resync=True, snapshot_last_update_id=1),
        collector_event(depth[-1][0] + 60_000, "session_stop"),
    ]
    write_partition(raw, "_collector", t0, events)
    write_partition(raw, "_malformed", t0 + 500, [raw_line(t0 + 500, "not json {", "_malformed")])
    snap_id = real_snapshot()["lastUpdateId"]
    snaps = [
        _book_snapshot(t0 + 1_000, snap_id, "in_sync"),
        _book_snapshot(t0 + 2_000, snap_id + 10, "in_sync"),
        _book_snapshot(t0 + 10_500, snap_id + 10, "gap_detected"),
        _book_snapshot(t0 + 12_100, snap_id + 50, "resynced"),
    ]
    lines = [json.dumps(s) for s in snaps]
    lines.append(lines[1])  # duplicate
    lines.append(json.dumps({**snaps[0], "sequence_status": "maybe"}))  # contract violation
    write_partition(book, "BTCUSDT", t0, lines)
    # still-open hour 11 partition: must be skipped
    hour11 = raw / "btcusdt@aggTrade" / "2026-12-11" / "11"
    hour11.mkdir(parents=True)
    (hour11 / "part-s2-000001.jsonl.inprogress").write_text(trade_lines[0] + "\n")
    return {"raw": raw, "book": book, "dropped_trade_id": dropped, "trades": len(trades), "t0": t0}


def _by_kind(results: list[Any]) -> dict[str, Any]:
    return {
        (r.kind + (f".{r.report.timeframe}" if r.kind == "candles" else "")): r for r in results
    }


def test_compact_day_dedup_gaps_and_idempotency(
    db: psycopg.Connection[Any], tmp_path: Path, later: datetime
) -> None:
    tree = build_tree(tmp_path / "live")
    store = DatasetStore(tmp_path / "data")
    opts = CompactionOptions(
        raw_dir=tree["raw"], book_dir=tree["book"], date="2026-12-11", now=later
    )
    results = _by_kind(compact_day(db, store, opts))
    assert set(results) == {
        "agg_trades",
        "candles.1m",
        "candles.1h",
        "candles.4h",
        "order_book_snapshots",
    }

    trades = results["agg_trades"]
    rep: DataQualityReport = trades.report
    assert trades.rows == tree["trades"] - 1
    assert rep.duplicate_count == 2
    assert rep.missing_count == 1
    assert rep.malformed_count == 3  # broken json, non-decimal price, torn last line
    assert rep.status == "fail"  # malformed records are a failing check
    checks = {c.check: c for c in rep.checks}
    assert checks["trade_id_sequence"].observed_count == 1
    assert str(tree["dropped_trade_id"]) in checks["trade_id_sequence"].examples[0]
    assert checks["reconnect_windows"].observed_count == 1
    assert checks["partitions_not_compacted"].observed_count == 1  # hour 11 still in progress
    assert checks["unparseable_frames"].observed_count == 1
    assert rep.max_timestamp_drift_ms == 40
    assert len(rep.gaps) >= 2  # disconnect window + trade id gap
    assert rep.dataset is not None
    df = store.read(trades.dataset)
    assert df["agg_trade_id"].is_sorted() and df["agg_trade_id"].n_unique() == df.height
    assert tree["dropped_trade_id"] not in df["agg_trade_id"].to_list()
    assert str(df.schema["trade_time"]) == "Datetime(time_unit='ms', time_zone='UTC')"
    assert df["price"].dtype.is_(df["quantity"].dtype)  # exact decimal strings

    k1m = results["candles.1m"]
    assert k1m.rows == 1 and k1m.report.missing_count == 0 and k1m.report.expected_rows == 1
    assert k1m.report.duplicate_count == 1  # the replayed last update is the closed candle
    row = store.read(k1m.dataset).row(0, named=True)
    assert (row["close_time"] - row["open_time"]).total_seconds() == 60
    assert results["candles.1h"].rows == 0 and results["candles.1h"].dataset is None

    book = results["order_book_snapshots"]
    brep = book.report
    assert book.rows == 4
    assert brep.duplicate_count == 1 and brep.malformed_count == 1
    bchecks = {c.check: c for c in brep.checks}
    assert bchecks["book_resyncs"].observed_count == 1
    assert bchecks["sequence_status"].observed_count == 1
    assert (
        bchecks["depth_update_sequence"].observed_count == 0
    )  # real recorded diffs are contiguous
    bdf = store.read(book.dataset)
    assert bdf.filter(bdf["sequence_status"] == "gap_detected")["bids"].to_list() == [[]]

    for r in results.values():
        assert r.report_published
        assert get_record(db, DataQualityReport, r.report.report_id) is not None

    # idempotency: same input -> same dataset versions, reports not re-published
    again = _by_kind(compact_day(db, store, opts))
    for key, r in again.items():
        first = results[key]
        assert r.dataset == first.dataset
        assert r.report.report_id == first.report.report_id
        assert not r.report_published

    # include_open_hours picks up finalized files of the current hour only (in-progress still skipped)
    open_opts = CompactionOptions(
        raw_dir=tree["raw"],
        book_dir=tree["book"],
        date="2026-12-11",
        now=later,
        include_open_hours=True,
    )
    assert _by_kind(compact_day(db, store, open_opts))["agg_trades"].dataset == trades.dataset


def test_reconnect_replay_is_deduplicated(
    db: psycopg.Connection[Any], tmp_path: Path, later: datetime
) -> None:
    """A resubscription replaying the same trades in a second session file yields identical data."""
    raw = tmp_path / "raw"
    trades = [envelope(f) for f in real_frames() if f["stream"] == "btcusdt@aggTrade"]
    write_partition(
        raw, "btcusdt@aggTrade", trades[0][0], [line for _, line in trades], name="part-a-000001"
    )
    write_partition(
        raw,
        "btcusdt@aggTrade",
        trades[0][0],
        [line for _, line in trades[6:]],
        name="part-b-000001",
    )
    store = DatasetStore(tmp_path / "data")
    opts = CompactionOptions(raw_dir=raw, book_dir=tmp_path / "none", date="2026-12-11", now=later)
    [res] = compact_day(db, store, opts)
    assert res.rows == len(trades) and res.report.duplicate_count == len(trades) - 6
    assert res.report.status == "pass"
    assert res.report.missing_count == 0 and not res.report.stale


def test_no_input_returns_nothing(
    db: psycopg.Connection[Any], tmp_path: Path, later: datetime
) -> None:
    opts = CompactionOptions(
        raw_dir=tmp_path / "raw", book_dir=tmp_path / "b", date="2026-12-11", now=later
    )
    assert compact_day(db, DatasetStore(tmp_path / "data"), opts) == []
    with pytest.raises(ValueError):
        compact_day(db, DatasetStore(tmp_path), CompactionOptions(tmp_path, tmp_path, "11-12-2026"))


def test_raw_line_helper_roundtrip() -> None:
    line = raw_line(1_796_983_320_040, {"x": 1}, "s", 1_796_983_320_000)
    assert json.loads(line)["exchange_event_time"] == "2026-12-11T10:02:00Z"

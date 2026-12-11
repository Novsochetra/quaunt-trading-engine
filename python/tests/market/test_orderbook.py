"""Diff-depth sequence validation (spot U/u, USD-M pu), resync, book metrics, bookDepth."""

from __future__ import annotations

import itertools
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal

import polars as pl
import pytest

from quantlab.contracts import to_payload
from quantlab.market.instruments import SPOT_BTCUSDT
from quantlab.market.orderbook import (
    DepthSnapshot,
    DepthUpdate,
    LocalOrderBook,
    book_depth_metrics,
    book_metrics,
    normalize_book_depth,
    snapshot_contract,
)
from quantlab.market.parsing import BOOK_DEPTH_COLUMNS, read_raw_csv

from .conftest import ARCHIVE, WS, load_json

T = datetime(2026, 12, 11, tzinfo=UTC)
D = Decimal


def real_events() -> list[DepthUpdate]:
    lines = (WS / "spot_depth_diff_events.jsonl").read_text().splitlines()
    return [DepthUpdate.from_ws(json.loads(x)["msg"]) for x in lines]


def real_snapshot() -> DepthSnapshot:
    rec = load_json(WS / "spot_depth_snapshot_for_events.json")
    return DepthSnapshot.from_rest(
        rec["payload"], datetime.fromtimestamp(rec["recv_ms"] / 1000, UTC)
    )


def test_real_spot_stream_synchronises_and_stays_in_sync() -> None:
    events = real_events()
    snap = real_snapshot()
    book = LocalOrderBook("spot")
    for ev in events[:5]:  # snapshot was requested after the 5th event (as recorded)
        assert book.on_update(ev).action == "buffered"
    out = book.on_snapshot(snap)
    assert out.action == "snapshot_applied"
    for ev in events[5:]:
        assert book.on_update(ev).action in ("applied", "ignored")
    assert book.state == "in_sync" and book.gaps == 0 and book.crossed == 0
    assert book.last_update_id == events[-1].final_update_id
    bb, ba = book.best_bid(), book.best_ask()
    assert bb is not None and ba is not None and bb[0] < ba[0]
    # consecutive real events chain exactly: U == previous u + 1
    for a, b in itertools.pairwise(events):
        assert b.first_update_id == a.final_update_id + 1
    assert book.sequence_status() == "in_sync"


def test_real_stream_gap_triggers_resync_and_recovers() -> None:
    events = real_events()
    snap = real_snapshot()
    book = LocalOrderBook("spot")
    for ev in events[:5]:
        book.on_update(ev)
    book.on_snapshot(snap)
    dropped = 20
    for ev in events[5:dropped]:
        book.on_update(ev)
    out = book.on_update(events[dropped + 1])  # event `dropped` lost (e.g. disconnect)
    assert out.action == "gap" and book.needs_resync and not book.bids
    assert book.sequence_status() == "gap_detected"
    # the old snapshot is now too old for the buffered event -> must refetch
    assert book.on_snapshot(snap).action == "snapshot_stale"
    for ev in events[dropped + 2 :]:
        assert book.on_update(ev).action == "buffered"
    fresh = DepthSnapshot(events[dropped + 1].final_update_id, snap.bids, snap.asks, T)
    assert book.on_snapshot(fresh).action == "snapshot_applied"
    assert book.state == "in_sync" and book.resyncs == 1 and book.sequence_status() == "resynced"
    assert book.last_update_id == events[-1].final_update_id


def ev(
    first: int,
    last: int,
    bids: Sequence[tuple[str, str]] = (),
    asks: Sequence[tuple[str, str]] = (),
    pu: int | None = None,
) -> DepthUpdate:
    """Diff event with first update id ``U``=first and final ``u``=last."""
    return DepthUpdate(
        first, last, tuple((D(p), D(q)) for p, q in bids), tuple((D(p), D(q)) for p, q in asks), pu
    )


def snap(last: int) -> DepthSnapshot:
    return DepthSnapshot(last, ((D("100"), D("1")), (D("99"), D("2"))), ((D("101"), D("1")),), T)


def test_spot_rules_drop_stale_and_bridge() -> None:
    book = LocalOrderBook("spot")
    book.on_update(ev(90, 95))  # entirely before snapshot -> discarded
    book.on_update(ev(96, 103, bids=[("100", "5")]))  # bridges lastUpdateId=100
    book.on_update(ev(104, 104, asks=[("101", "0")]))  # removes level
    assert book.on_snapshot(snap(100)).action == "snapshot_applied"
    assert book.bids[D("100")] == D("5") and D("101") not in book.asks
    assert book.last_update_id == 104 and book.ignored == 1
    assert book.on_update(ev(100, 104)).action == "ignored"  # replay
    assert book.on_update(ev(106, 107)).action == "gap"  # 105 missing


def test_spot_snapshot_older_than_first_event_is_refused() -> None:
    book = LocalOrderBook("spot")
    book.on_update(ev(200, 210))
    assert book.on_snapshot(snap(150)).action == "snapshot_stale"
    assert book.state == "awaiting_snapshot"


def test_futures_pu_chain_and_first_event_rule() -> None:
    book = LocalOrderBook("usdm_perp")
    book.on_update(ev(90, 99, pu=89))  # u < lastUpdateId -> dropped
    book.on_update(ev(95, 105, bids=[("100", "3")], pu=99))  # U <= 100 <= u: first event
    book.on_update(ev(106, 110, pu=105))
    assert book.on_snapshot(snap(100)).action == "snapshot_applied"
    assert book.state == "in_sync" and book.last_update_id == 110 and book.bids[D("100")] == D("3")
    assert book.on_update(ev(111, 115, pu=110)).action == "applied"
    out = book.on_update(ev(120, 125, pu=118))  # pu != previous u
    assert out.action == "gap" and "pu=118" in out.detail


def test_futures_first_event_must_straddle_snapshot() -> None:
    book = LocalOrderBook("usdm_perp")
    assert book.on_snapshot(snap(100)).action == "snapshot_applied"
    assert book.state == "syncing"
    assert book.on_update(ev(102, 108, pu=101)).action == "gap"  # U > lastUpdateId


def test_futures_removing_absent_level_is_normal() -> None:
    book = LocalOrderBook("usdm_perp")
    book.on_snapshot(snap(100))
    assert book.on_update(ev(100, 101, bids=[("42", "0")], pu=99)).action == "applied"
    assert D("42") not in book.bids


def test_from_ws_handles_combined_stream_and_rejects_malformed() -> None:
    msg = {
        "stream": "btcusdt@depth",
        "data": {
            "e": "depthUpdate",
            "E": 1,
            "s": "BTCUSDT",
            "U": 1,
            "u": 2,
            "b": [["1.0", "2"]],
            "a": [],
        },
    }
    assert DepthUpdate.from_ws(msg).bids == ((D("1.0"), D("2")),)
    with pytest.raises(ValueError):
        DepthUpdate.from_ws({"e": "depthUpdate", "U": 5, "u": 4, "b": [], "a": []})
    with pytest.raises(ValueError):
        DepthUpdate.from_ws({"e": "depthUpdate", "U": 1, "u": 2, "b": [["x", "1"]], "a": []})
    with pytest.raises(ValueError):
        DepthUpdate.from_ws({"e": "trade"})


def test_book_metrics_hand_computed() -> None:
    bids = [(D("99.99"), D("2")), (D("99.00"), D("10"))]
    asks = [(D("100.01"), D("1"))]
    m = book_metrics(bids, asks, bands_bps=(10, 200))
    assert m["mid_price"] == pytest.approx(100.0)
    assert m["spread_bps"] == pytest.approx(2.0)
    bid10, ask10 = 99.99 * 2, 100.01
    assert m["depth_imbalance_10bps"] == pytest.approx((bid10 - ask10) / (bid10 + ask10))
    assert m["depth_notional_200bps"] == pytest.approx(bid10 + 990 + ask10)
    assert book_metrics([(D("101"), D("1"))], asks)["spread_bps"] is None  # crossed -> unavailable


def test_snapshot_contract_from_real_rest_depth() -> None:
    raw = load_json(ARCHIVE.parent / "rest/spot_depth_limit20.json")
    s = DepthSnapshot.from_rest(raw, T)
    c = snapshot_contract(
        instrument=SPOT_BTCUSDT,
        bids=s.bids,
        asks=s.asks,
        last_update_id=s.last_update_id,
        receive_time=T,
        exchange_time=None,
        depth_limit=10,
        sequence_status="in_sync",
        sampling_interval_ms=None,
        source="https://data-api.binance.vision/api/v3/depth",
    )
    p = to_payload(c)
    assert len(p["bids"]) == 10 and p["bids"][0] == raw["bids"][0]  # exact strings, best first
    assert float(p["bids"][0][0]) > float(p["bids"][1][0])


def test_book_depth_archive_parsing_and_imbalance() -> None:
    raw = read_raw_csv(
        (ARCHIVE / "futures_um_bookDepth_BTCUSDT-2026-12-09_first120.csv").read_bytes(),
        BOOK_DEPTH_COLUMNS,
    )
    assert raw.header == ("timestamp", "percentage", "depth", "notional")
    depth, bad = normalize_book_depth(raw.frame)
    assert bad == 0 and depth.height == 120
    m = book_depth_metrics(depth)
    assert m.height == 10
    first = m.row(0, named=True)
    assert first["observed_at"] == datetime(2026, 12, 9, 0, 0, 2, tzinfo=UTC)
    exp = (106123817.6811 - 86721632.8453) / (106123817.6811 + 86721632.8453)
    assert first["book_depth_imbalance_1pct"] == pytest.approx(exp)
    assert m["book_depth_imbalance_5pct"].is_not_null().all()
    assert isinstance(m, pl.DataFrame)

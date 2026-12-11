from pathlib import Path
from typing import Any

import pytest

from quantlab.market.live.compaction import (
    StreamInput,
    Window,
    agg_trade_row,
    collector_windows,
    depth_sequence_gaps,
    kline_row,
)
from quantlab.market.live.rawfiles import RawRecord

from .conftest import real_frames


def _first(stream: str) -> dict[str, Any]:
    return next(f["data"] for f in real_frames() if f["stream"] == stream)


def test_real_agg_trade_row() -> None:
    data = _first("btcusdt@aggTrade")
    row = agg_trade_row(data, "BTCUSDT")
    assert row["agg_trade_id"] == data["a"] and row["price"] == data["p"]
    assert row["is_buyer_maker"] is data["m"]


@pytest.mark.parametrize(
    ("patch", "msg"),
    [
        ({"p": 1.5}, "decimal"),
        ({"a": -1}, "integer"),
        ({"m": "no"}, "boolean"),
        ({"s": "ETHUSDT"}, "symbol"),
        ({"e": "trade"}, "aggTrade"),
        ({"f": 10, "l": 5}, "first trade id"),
    ],
)
def test_malformed_agg_trades(patch: dict[str, Any], msg: str) -> None:
    with pytest.raises(ValueError, match=msg):
        agg_trade_row({**_first("btcusdt@aggTrade"), **patch}, "BTCUSDT")


def test_real_klines_closed_only_and_boundaries() -> None:
    open_kline = _first("btcusdt@kline_1h")
    assert kline_row(open_kline, "BTCUSDT") is None  # k.x == false -> not a closed candle
    closed = next(
        f["data"]
        for f in real_frames()
        if f["stream"] == "btcusdt@kline_1m" and f["data"]["k"]["x"]
    )
    row = kline_row(closed, "BTCUSDT")
    assert row is not None
    assert row["close_time"] - row["open_time"] == 60_000  # exclusive close (T + 1 ms)
    assert row["close_time"] == closed["k"]["T"] + 1
    bad = {**closed, "k": {**closed["k"], "T": closed["k"]["T"] + 5}}
    with pytest.raises(ValueError, match="boundary"):
        kline_row(bad, "BTCUSDT")
    inconsistent = {**closed, "k": {**closed["k"], "h": "1.0"}}
    with pytest.raises(ValueError, match="OHLC"):
        kline_row(inconsistent, "BTCUSDT")


def _rec(i: int, payload: Any) -> RawRecord:
    return RawRecord(Path("x"), i, 1_000 + i, None, "s", payload)


def test_depth_sequence_gaps_on_real_events() -> None:
    events = [f["data"] for f in real_frames() if f["stream"] == "btcusdt@depth@100ms"]
    recs = [_rec(i, e) for i, e in enumerate(events)]
    assert depth_sequence_gaps_from(recs) == ([], 0)
    # drop one event and replay two -> 1 gap, 2 duplicates (synthetic manipulation of real events)
    manipulated = [*recs[:10], *recs[11:20], recs[18], recs[19], *recs[20:]]
    gaps, dups = depth_sequence_gaps_from(manipulated)
    assert len(gaps) == 1 and dups == 2
    assert f"after u={events[9]['u']}" in gaps[0].detail


def depth_sequence_gaps_from(recs: list[RawRecord]) -> tuple[list[Window], int]:
    gaps, dups, bad = depth_sequence_gaps(StreamInput("s", [], records=recs), "spot")
    assert bad == []
    return gaps, dups


def test_futures_pu_rule_synthetic() -> None:
    synthetic = [
        {"e": "depthUpdate", "U": 10, "u": 15, "pu": 9},
        {"e": "depthUpdate", "U": 18, "u": 20, "pu": 15},
        {"e": "depthUpdate", "U": 25, "u": 30, "pu": 22},  # pu break
    ]
    gaps, _, _ = depth_sequence_gaps(
        StreamInput("s", [], records=[_rec(i, p) for i, p in enumerate(synthetic)]), "usdm_perp"
    )
    assert len(gaps) == 1


def test_collector_windows_synthetic_events() -> None:
    def ev(at: int, type_: str, session: str = "a", **kw: Any) -> dict[str, Any]:
        return {"type": type_, "session_id": session, "_at_ms": at, "_receive_ms": at, **kw}

    events = [
        ev(0, "session_start", symbol="BTCUSDT"),
        ev(100, "ws_disconnected", code=1006, reason="x"),
        ev(110, "book_invalidated"),
        ev(900, "ws_connected"),
        ev(1500, "book_synced", resync=True),
        ev(2000, "stale_start", stream="btcusdt@aggTrade"),
        ev(2600, "stale_end", stream="btcusdt@aggTrade"),
        ev(2700, "stale_start", stream="other"),
        ev(3000, "session_stop"),
        ev(5000, "session_start", session="b", symbol="BTCUSDT"),
        ev(5100, "ws_disconnected", session="b"),
        ev(5200, "session_start", session="c", symbol="ETHUSDT"),
    ]
    w = collector_windows(events, "BTCUSDT", ["btcusdt@aggTrade"])
    kinds = [(x.kind, x.start_ms, x.end_ms) for x in w]
    assert ("disconnect", 100, 900) in kinds
    assert next(x for x in w if x.kind == "disconnect").detail == "code=1006 reason=x"
    assert ("book_resync", 110, 1500) in kinds
    assert ("stale", 2000, 2600) in kinds
    assert ("collector_downtime", 3000, 5000) in kinds
    assert ("unterminated", 5100, 5100) in kinds
    assert not any(x.detail == "other" for x in w)

from datetime import UTC, datetime
from pathlib import Path

import pytest

from quantlab.market.live.rawfiles import (
    MalformedLine,
    RawRecord,
    discover,
    iter_file,
    parse_raw_line,
)

from .conftest import envelope, real_frames, write_partition


def test_parse_real_envelope() -> None:
    frame = real_frames()[1]
    receive, line = envelope(frame)
    r_ms, e_ms, stream, payload = parse_raw_line(line)
    assert (r_ms, stream) == (receive, frame["stream"])
    assert e_ms == frame["data"]["E"]
    assert payload == frame["data"]


@pytest.mark.parametrize(
    "line",
    [
        "not json",
        "[]",
        '{"receive_time":"2026-12-11T10:00:00Z","stream":"x","payload":{}}',
        '{"receive_time":"2026-12-11T10:00:00","exchange_event_time":null,"stream":"x","payload":{}}',
        '{"receive_time":"2026-12-11T10:00:00Z","exchange_event_time":null,"stream":"","payload":{}}',
    ],
)
def test_malformed_envelopes_rejected(line: str) -> None:
    with pytest.raises(ValueError):
        parse_raw_line(line)


def test_discover_completeness_and_torn_lines(tmp_path: Path) -> None:
    frames = [f for f in real_frames() if f["stream"] == "btcusdt@aggTrade"]
    receive, line = envelope(frames[0])
    p = write_partition(tmp_path, "btcusdt@aggTrade", receive, [line])
    with p.open("a") as fh:
        fh.write('{"receive_time": "2026')  # torn last line (crash)
    (p.parent.parent / "11").mkdir()
    (p.parent.parent / "11" / "part-s2-000001.jsonl.inprogress").write_text("")
    parts = discover(tmp_path, "btcusdt@aggTrade", "2026-12-11")
    assert [x.start.hour for x in parts] == [10, 11]
    noon = datetime(2026, 12, 11, 12, tzinfo=UTC)
    assert parts[0].is_complete(noon) and not parts[0].is_complete(
        datetime(2026, 12, 11, 10, 30, tzinfo=UTC)
    )
    assert not parts[1].is_complete(noon) and not parts[1].is_finalized()
    items = list(iter_file(p))
    assert isinstance(items[0], RawRecord)
    assert isinstance(items[1], MalformedLine) and "truncated" in items[1].reason
    assert discover(tmp_path, "nope", "2026-12-11") == []
    with pytest.raises(ValueError):
        discover(tmp_path, "btcusdt@aggTrade", "2026/12/11")

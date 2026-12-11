"""Helpers building live-collector output trees for compaction tests.

Payloads come from REAL frames recorded from data-stream.binance.vision (fixtures of the TS
collector, see ts/market-collector/test/fixtures/README.md). The collector envelope (receive time =
exchange event time + 40 ms) and all duplicates / malformed lines / collector events are SYNTHETIC
test scaffolding generated here.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from quantlab.common.paths import repo_root
from quantlab.common.timeutils import from_ms, to_iso_z

FIXTURES = repo_root() / "ts" / "market-collector" / "test" / "fixtures"
RECEIVE_DELAY_MS = 40


def real_frames() -> list[dict[str, Any]]:
    lines = (FIXTURES / "spot_stream_messages.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines if line]


def real_snapshot() -> dict[str, Any]:
    snap: dict[str, Any] = json.loads((FIXTURES / "spot_depth_snapshot_limit100.json").read_text())
    return snap


def raw_line(receive_ms: int, payload: Any, stream: str, event_ms: int | None = None) -> str:
    return json.dumps(
        {
            "receive_time": to_iso_z(from_ms(receive_ms)),
            "exchange_event_time": None if event_ms is None else to_iso_z(from_ms(event_ms)),
            "stream": stream,
            "payload": payload,
        },
        separators=(",", ":"),
    )


def envelope(frame: dict[str, Any]) -> tuple[int, str]:
    data = frame["data"]
    receive = int(data["E"]) + RECEIVE_DELAY_MS
    return receive, raw_line(receive, data, frame["stream"], int(data["E"]))


def write_partition(
    root: Path, stream: str, receive_ms: int, lines: list[str], name: str = "part-s1-000001"
) -> Path:
    t = from_ms(receive_ms)
    d = root / stream / t.strftime("%Y-%m-%d") / t.strftime("%H")
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{name}.jsonl"
    path.write_text("".join(f"{line}\n" for line in lines))
    return path


def collector_event(at_ms: int, type_: str, session: str = "s1", **fields: Any) -> str:
    payload = {"type": type_, "at": to_iso_z(from_ms(at_ms)), "session_id": session, **fields}
    return raw_line(at_ms, payload, "_collector")


@pytest.fixture
def later() -> datetime:
    """A 'now' after the fixture hour (2026-12-11 10:xx UTC) so that hour is complete."""
    return datetime(2026, 12, 11, 12, 0, tzinfo=UTC)

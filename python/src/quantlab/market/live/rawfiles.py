"""Discovery and parsing of the live collector's raw JSONL partitions.

Layout written by ``ts/market-collector`` (UTC, partitioned by *receive* time)::

    <root>/<stream>/<YYYY-MM-DD>/<HH>/part-<session>-<seq>.jsonl            completed (immutable)
    <root>/<stream>/<YYYY-MM-DD>/<HH>/part-<session>-<seq>.jsonl.inprogress  being written

Every line is ``{"receive_time", "exchange_event_time", "stream", "payload"}``. Only completed
``.jsonl`` files are read. An hour partition is *complete* when the hour has ended and it holds no
``.inprogress`` file.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from quantlab.common.timeutils import parse_utc, to_ms

IN_PROGRESS_SUFFIX = ".jsonl.inprogress"
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RAW_KEYS = ("receive_time", "exchange_event_time", "stream", "payload")


@dataclass(frozen=True)
class HourPartition:
    stream: str
    start: datetime
    path: Path
    files: tuple[Path, ...]
    in_progress: tuple[Path, ...]

    @property
    def end(self) -> datetime:
        return self.start + timedelta(hours=1)

    def is_complete(self, now: datetime) -> bool:
        return not self.in_progress and self.end <= now

    def is_finalized(self) -> bool:
        """All files closed (e.g. the collector stopped) although the hour may not be over."""
        return not self.in_progress


@dataclass(frozen=True)
class RawRecord:
    file: Path
    line_no: int
    receive_ms: int
    event_ms: int | None
    stream: str
    payload: Any


@dataclass(frozen=True)
class MalformedLine:
    file: Path
    line_no: int
    reason: str

    def example(self, root: Path) -> str:
        try:
            rel = self.file.relative_to(root)
        except ValueError:
            rel = self.file
        return f"{rel}:{self.line_no}: {self.reason}"


def validate_date(date: str) -> datetime:
    if not _DATE_RE.match(date):
        raise ValueError(f"date must be YYYY-MM-DD, got {date!r}")
    return datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=UTC)


def discover(root: Path, stream: str, date: str) -> list[HourPartition]:
    """Hour partitions of ``stream`` for ``date`` (sorted by hour)."""
    day = validate_date(date)
    base = root / stream / date
    if not base.is_dir():
        return []
    out: list[HourPartition] = []
    for hour_dir in sorted(p for p in base.iterdir() if p.is_dir()):
        if not re.fullmatch(r"\d{2}", hour_dir.name) or int(hour_dir.name) > 23:
            continue
        files = tuple(sorted(p for p in hour_dir.iterdir() if p.name.endswith(".jsonl")))
        in_progress = tuple(
            sorted(p for p in hour_dir.iterdir() if p.name.endswith(IN_PROGRESS_SUFFIX))
        )
        start = day + timedelta(hours=int(hour_dir.name))
        out.append(HourPartition(stream, start, hour_dir, files, in_progress))
    return out


def list_streams(root: Path) -> list[str]:
    if not root.is_dir():
        return []
    return sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))


def _iso_ms(value: Any, field: str) -> int:
    if not isinstance(value, str):
        raise ValueError(f"{field} not a string")
    return to_ms(parse_utc(value))


def parse_raw_line(text: str) -> tuple[int, int | None, str, Any]:
    """Parse one raw line; raises ``ValueError`` when malformed."""
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON ({exc.msg})") from None
    if not isinstance(obj, dict) or tuple(obj) != _RAW_KEYS:
        raise ValueError("unexpected envelope keys")
    receive_ms = _iso_ms(obj["receive_time"], "receive_time")
    ev = obj["exchange_event_time"]
    event_ms = None if ev is None else _iso_ms(ev, "exchange_event_time")
    stream = obj["stream"]
    if not isinstance(stream, str) or not stream:
        raise ValueError("stream missing")
    return receive_ms, event_ms, stream, obj["payload"]


def iter_file(path: Path) -> Iterator[RawRecord | MalformedLine]:
    """Yield parsed records / malformed markers. A torn last line (no newline) is malformed."""
    data = path.read_bytes()
    lines = data.split(b"\n")
    torn = lines[-1] != b""
    if not torn:
        lines = lines[:-1]
    for i, raw in enumerate(lines, start=1):
        if torn and i == len(lines):
            yield MalformedLine(path, i, "truncated last line (no newline)")
            continue
        try:
            receive_ms, event_ms, stream, payload = parse_raw_line(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            yield MalformedLine(path, i, str(exc))
            continue
        yield RawRecord(path, i, receive_ms, event_ms, stream, payload)


def iter_json_lines(path: Path) -> Iterator[tuple[int, Any] | MalformedLine]:
    """Plain JSONL (e.g. OrderBookSnapshot files): yields ``(line_no, obj)`` or malformed markers."""
    data = path.read_bytes()
    lines = data.split(b"\n")
    torn = lines[-1] != b""
    if not torn:
        lines = lines[:-1]
    for i, raw in enumerate(lines, start=1):
        if torn and i == len(lines):
            yield MalformedLine(path, i, "truncated last line (no newline)")
            continue
        try:
            yield i, json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            yield MalformedLine(path, i, f"invalid JSON ({exc})")

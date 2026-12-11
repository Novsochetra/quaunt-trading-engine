"""UTC time utilities and candle-boundary semantics.

Conventions (tested):
* All datetimes are timezone-aware UTC. Naive datetimes are rejected.
* A candle with ``open_time = t`` covers the half-open interval ``[t, t + interval)``; its
  ``close_time`` is ``t + interval`` (exclusive). Binance reports ``close_time`` as
  ``t + interval - 1ms``; adapters normalise to the exclusive convention.
* A candle is *closed* (usable) at time ``now`` only if ``close_time <= now``.
* Information from a candle may be used for decisions at or after its ``close_time`` - never earlier.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

INTERVAL_SECONDS: dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
}

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

Clock = Callable[[], datetime]


def system_clock() -> datetime:
    return datetime.now(UTC)


def ensure_utc(dt: datetime) -> datetime:
    """Return ``dt`` as UTC. Raises on naive datetimes (ambiguous)."""
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        raise ValueError(f"naive datetime not allowed: {dt!r}")
    return dt.astimezone(UTC)


def interval_delta(interval: str) -> timedelta:
    try:
        return timedelta(seconds=INTERVAL_SECONDS[interval])
    except KeyError:
        raise ValueError(f"unsupported interval {interval!r}") from None


def interval_ms(interval: str) -> int:
    return int(interval_delta(interval).total_seconds()) * 1000


def from_ms(ms: int) -> datetime:
    return _EPOCH + timedelta(milliseconds=ms)


def to_ms(dt: datetime) -> int:
    delta = ensure_utc(dt) - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1000 + delta.microseconds // 1000


def floor_time(dt: datetime, interval: str) -> datetime:
    """Floor ``dt`` to the start of its candle (epoch-aligned, UTC)."""
    step = interval_ms(interval)
    return from_ms((to_ms(dt) // step) * step)


def candle_close_time(open_time: datetime, interval: str) -> datetime:
    return ensure_utc(open_time) + interval_delta(interval)


def is_candle_closed(open_time: datetime, interval: str, now: datetime) -> bool:
    return candle_close_time(open_time, interval) <= ensure_utc(now)


def last_closed_open_time(now: datetime, interval: str) -> datetime:
    """Open time of the most recent fully closed candle at ``now``."""
    return floor_time(now, interval) - interval_delta(interval)


def to_iso_z(dt: datetime) -> str:
    """Format as ISO-8601 UTC with 'Z' suffix (millisecond precision when needed)."""
    dt = ensure_utc(dt)
    if dt.microsecond:
        return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(value: str) -> datetime:
    """Parse an ISO-8601 timestamp; requires explicit offset ('Z' or +00:00 etc.)."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return ensure_utc(dt)


def expected_open_times(start: datetime, end: datetime, interval: str) -> list[datetime]:
    """All candle open times in the half-open range [start, end), aligned to the interval."""
    step = interval_delta(interval)
    t = floor_time(start, interval)
    if t < ensure_utc(start):
        t += step
    out: list[datetime] = []
    end = ensure_utc(end)
    while t < end:
        out.append(t)
        t += step
    return out

from datetime import UTC, datetime, timedelta, timezone

import pytest

from quantlab.common import timeutils as tu


def dt(*a: int) -> datetime:
    return datetime(*a, tzinfo=UTC)


def test_naive_datetime_rejected() -> None:
    with pytest.raises(ValueError):
        tu.ensure_utc(datetime(2024, 1, 1))  # noqa: DTZ001


def test_non_utc_converted() -> None:
    plus2 = datetime(2024, 1, 1, 2, tzinfo=timezone(timedelta(hours=2)))
    assert tu.ensure_utc(plus2) == dt(2024, 1, 1, 0)


@pytest.mark.parametrize(
    ("ts", "interval", "expected"),
    [
        (dt(2024, 1, 1, 13, 59, 59), "1h", dt(2024, 1, 1, 13)),
        (dt(2024, 1, 1, 13, 0, 0), "1h", dt(2024, 1, 1, 13)),
        (dt(2024, 1, 1, 3, 59), "4h", dt(2024, 1, 1, 0)),
        (dt(2024, 1, 1, 4, 0), "4h", dt(2024, 1, 1, 4)),
    ],
)
def test_floor_time(ts: datetime, interval: str, expected: datetime) -> None:
    assert tu.floor_time(ts, interval) == expected


def test_candle_closed_semantics() -> None:
    open_t = dt(2024, 1, 1, 10)
    assert tu.candle_close_time(open_t, "1h") == dt(2024, 1, 1, 11)
    assert not tu.is_candle_closed(open_t, "1h", dt(2024, 1, 1, 10, 59, 59))
    assert tu.is_candle_closed(open_t, "1h", dt(2024, 1, 1, 11))


def test_last_closed_open_time() -> None:
    assert tu.last_closed_open_time(dt(2024, 1, 1, 11, 30), "1h") == dt(2024, 1, 1, 10)
    assert tu.last_closed_open_time(dt(2024, 1, 1, 11, 0), "1h") == dt(2024, 1, 1, 10)


def test_ms_roundtrip() -> None:
    t = dt(2024, 5, 6, 7, 8, 9)
    assert tu.from_ms(tu.to_ms(t)) == t
    assert tu.to_ms(dt(1970, 1, 1)) == 0


def test_iso_z() -> None:
    assert tu.to_iso_z(dt(2024, 1, 1)) == "2024-01-01T00:00:00Z"
    assert tu.parse_utc("2024-01-01T00:00:00Z") == dt(2024, 1, 1)
    with pytest.raises(ValueError):
        tu.parse_utc("2024-01-01T00:00:00")


def test_expected_open_times_half_open() -> None:
    got = tu.expected_open_times(dt(2024, 1, 1, 0, 30), dt(2024, 1, 1, 3), "1h")
    assert got == [dt(2024, 1, 1, 1), dt(2024, 1, 1, 2)]
    assert tu.expected_open_times(dt(2024, 1, 1), dt(2024, 1, 1), "1h") == []


def test_unsupported_interval() -> None:
    with pytest.raises(ValueError):
        tu.interval_ms("7m")

"""Candle parsing/normalisation: real archive files (ms + us), UTC/close semantics, bad data."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import polars as pl
import pytest

from quantlab.market.adapters.archive import read_zip_csv
from quantlab.market.candles import (
    CANDLE_SCHEMA,
    compare_candles,
    find_gaps,
    merge_series,
    normalize_klines,
    resample_candles,
)
from quantlab.market.parsing import (
    KLINE_COLUMNS,
    epoch_to_us,
    epoch_unit,
    json_rows_to_raw,
    read_raw_csv,
)

from .conftest import ARCHIVE, REST, load_json, synthetic_candles

NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)
SPOT_2023 = ARCHIVE / "spot/daily/klines/BTCUSDT/1h/BTCUSDT-1h-2023-01-01.zip"
SPOT_2026 = ARCHIVE / "spot/daily/klines/BTCUSDT/1h/BTCUSDT-1h-2026-12-09.zip"
SPOT_2026_4H = ARCHIVE / "spot/daily/klines/BTCUSDT/4h/BTCUSDT-4h-2026-12-09.zip"
PERP_2026 = ARCHIVE / "futures/um/daily/klines/BTCUSDT/1h/BTCUSDT-1h-2026-12-09.zip"
PERP_2026_4H = ARCHIVE / "futures/um/daily/klines/BTCUSDT/4h/BTCUSDT-4h-2026-12-09.zip"


def norm(path_or_raw: object, interval: str = "1h", now: datetime = NOW):  # type: ignore[no-untyped-def]
    raw = (
        read_raw_csv(read_zip_csv(path_or_raw), KLINE_COLUMNS).frame  # type: ignore[arg-type]
        if not isinstance(path_or_raw, pl.DataFrame)
        else path_or_raw
    )
    return normalize_klines(
        raw, interval, source="test", source_uri="test://x", now=now, ingested_at=now
    )


@pytest.mark.parametrize(
    ("value", "unit"),
    [
        (1_672_531_200, "s"),
        (1_672_531_200_000, "ms"),
        (1_735_689_600_000_000, "us"),
        (1_735_689_600_000_000_000, "ns"),
    ],
)
def test_epoch_unit_detection(value: int, unit: str) -> None:
    assert epoch_unit(value) == unit
    us = pl.select(epoch_to_us(pl.lit(value, pl.Int64))).item()
    assert us in (1_672_531_200_000_000, 1_735_689_600_000_000)


def test_header_detection_spot_vs_futures() -> None:
    spot = read_raw_csv(read_zip_csv(SPOT_2026), KLINE_COLUMNS)
    perp = read_raw_csv(read_zip_csv(PERP_2026), KLINE_COLUMNS)
    assert spot.header is None and spot.frame.height == 24
    assert perp.header is not None and perp.header[0] == "open_time" and perp.frame.height == 24


def test_ms_and_us_files_normalise_identically_to_utc_exclusive_close() -> None:
    old = norm(SPOT_2023)  # 2023: milliseconds
    new = norm(SPOT_2026)  # 2025+: microseconds
    for b, day in (
        (old, datetime(2023, 1, 1, tzinfo=UTC)),
        (new, datetime(2026, 12, 9, tzinfo=UTC)),
    ):
        c = b.candles
        assert c.height == 24 and b.stats.malformed == 0
        assert c.schema == CANDLE_SCHEMA
        assert c["open_time"][0] == day
        assert str(c["open_time"].dtype.time_zone) == "UTC"  # type: ignore[union-attr]
        # close_time is exclusive: exactly open + 1h (Binance's t+1h-1unit normalised)
        assert (c["close_time"] - c["open_time"]).unique().to_list() == [timedelta(hours=1)]
        assert c["close_time"][-1] == day + timedelta(days=1)
        assert b.stats.max_boundary_drift_ms == 0
    # the raw layer keeps the exact source strings (us in 2026)
    assert new.raw["open_time"][0] == "1796774400000000"
    assert old.raw["open_time"][0] == "1672531200000"
    assert new.candles["close"][0] == pytest.approx(47370.88)


def test_closed_candle_semantics_drop_unclosed_rest_candle() -> None:
    rows = load_json(REST / "spot_klines_1h_limit5.json")  # recorded 2026-12-11T10:21:35Z
    raw = json_rows_to_raw(rows, KLINE_COLUMNS)
    recorded_at = datetime(2026, 12, 11, 10, 21, 35, tzinfo=UTC)
    b = norm(raw, now=recorded_at)
    assert b.stats.unclosed_dropped == 1
    assert b.candles["open_time"].max() == datetime(2026, 12, 11, 9, tzinfo=UTC)
    assert (b.candles["close_time"] <= recorded_at).all()
    # exactly at the close boundary the candle counts as closed
    at_close = norm(raw, now=datetime(2026, 12, 11, 11, tzinfo=UTC))
    assert at_close.stats.unclosed_dropped == 0 and at_close.candles.height == 5
    # the unclosed row is not kept in the raw layer either
    assert b.raw.height == 4


def _raw_rows(rows: list[list[object]]) -> pl.DataFrame:
    return json_rows_to_raw(rows, KLINE_COLUMNS)


def _row(
    open_ms: int, o: str = "100", h: str = "110", lo: str = "90", c: str = "105", **kw: str
) -> list[object]:
    close_ms = open_ms + 3_600_000 - 1
    row: list[object] = [open_ms, o, h, lo, c, "10", close_ms, "1000", 5, "4", "400", "0"]
    for k, v in kw.items():
        row[KLINE_COLUMNS.index(k)] = v
    return row


T0 = 1_704_067_200_000  # 2024-01-01T00:00Z (synthetic rows)


def test_malformed_rows_are_rejected_and_kept_in_raw() -> None:
    rows = [
        _row(T0),
        _row(T0 + 3_600_000, h="99"),  # high < open/close
        _row(T0 + 2 * 3_600_000, c="abc"),  # unparseable
        _row(T0 + 3 * 3_600_000 + 1000),  # misaligned open time
        _row(T0 + 4 * 3_600_000, close_time=str(T0 + 4 * 3_600_000 + 1_800_000)),  # wrong close
        _row(T0 + 5 * 3_600_000, taker_buy_volume="11"),  # taker > volume
        _row(T0 + 6 * 3_600_000, volume="-1"),  # negative volume
        _row(T0 + 7 * 3_600_000, o="0", lo="0"),  # non-positive price
        [T0 + 8 * 3_600_000, "1", "2"],  # short row
    ]
    b = norm(_raw_rows(rows))
    assert b.candles.height == 1
    assert b.stats.malformed == 8
    assert b.stats.malformed_by_reason == {
        "close_time_boundary": 1,
        "misaligned_open_time": 1,
        "negative_volume": 1,
        "non_positive_price": 1,
        "ohlc_inconsistent": 1,
        "taker_volume_exceeds_volume": 1,
        "unparseable": 2,
    }
    assert b.raw.height == 9  # raw layer keeps rejected rows with their reason
    assert b.raw["validation_error"].null_count() == 1
    # Binance close should be open+1h-1ms; it is 1_799_999 ms early
    assert b.stats.max_boundary_drift_ms == 1_799_999


def test_duplicates_and_out_of_order_are_counted_and_resolved() -> None:
    rows = [_row(T0 + 2 * 3_600_000), _row(T0), _row(T0 + 3_600_000), _row(T0), _row(T0, c="104")]
    b = norm(_raw_rows(rows))
    assert b.candles["open_time"].is_sorted() and b.candles.height == 3
    assert b.stats.duplicates == 2
    assert b.stats.duplicate_conflicts == 1  # one duplicate had different values
    assert b.stats.out_of_order == 4  # rows received earlier than an already-seen time
    first = b.candles.filter(pl.col("open_time") == datetime(2024, 1, 1, tzinfo=UTC))
    assert first["close"].item() == 105.0  # first occurrence wins


def test_premium_index_may_be_negative() -> None:
    raw = read_raw_csv(
        read_zip_csv(
            ARCHIVE / "futures/um/daily/premiumIndexKlines/BTCUSDT/1h/BTCUSDT-1h-2026-12-09.zip"
        ),
        KLINE_COLUMNS,
    ).frame
    strict = normalize_klines(raw, "1h", source="t", source_uri="t", now=NOW, ingested_at=NOW)
    loose = normalize_klines(
        raw, "1h", source="t", source_uri="t", now=NOW, ingested_at=NOW, prices_positive=False
    )
    assert loose.candles.height == 24
    assert (loose.candles["low"] < 0).any()
    assert strict.stats.malformed_by_reason.get("non_positive_price", 0) > 0


@pytest.mark.parametrize(("h1", "h4"), [(SPOT_2026, SPOT_2026_4H), (PERP_2026, PERP_2026_4H)])
def test_real_1h_resampled_matches_native_4h(h1: object, h4: object) -> None:
    one = norm(h1).candles
    four = norm(h4, "4h").candles
    rs = resample_candles(one, "1h", "4h")
    assert rs.height == 6 == four.height
    assert compare_candles(four, rs).height == 0
    # a corrupted native candle is reported
    bad = four.with_columns(
        pl.when(pl.col("open_time") == four["open_time"][2])
        .then(pl.col("high") + 1)
        .otherwise(pl.col("high"))
        .alias("high")
    )
    mism = compare_candles(bad, rs)
    assert mism.height == 1 and mism["mismatch"][0].to_list() == ["high"]


def test_resample_requires_complete_groups() -> None:
    c = synthetic_candles(10)  # 00:00 .. 09:00 -> only 00-04 and 04-08 groups complete
    rs = resample_candles(c, "1h", "4h")
    assert rs.height == 2
    assert rs["close_time"].to_list()[-1] == datetime(2024, 1, 1, 8, tzinfo=UTC)


def test_find_gaps_half_open_ranges() -> None:
    c = synthetic_candles(10).filter(~pl.col("open_time").dt.hour().is_in([3, 4, 7]))
    gaps = find_gaps(
        c["open_time"], datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 1, 12, tzinfo=UTC), "1h"
    )
    h = lambda x: datetime(2024, 1, 1, x, tzinfo=UTC)  # noqa: E731
    assert gaps == [(h(3), h(5)), (h(7), h(8)), (h(10), h(12))]


def test_merge_series_first_write_wins_and_reports_conflicts() -> None:
    base = synthetic_candles(5)
    incoming = synthetic_candles(7).with_columns(
        pl.when(pl.col("open_time") == base["open_time"][1])
        .then(pl.col("close") * 2)
        .otherwise(pl.col("close"))
        .alias("close")
    )
    m = merge_series(base, incoming, "open_time", ("close",))
    assert m.added == 2 and m.conflicts == 1 and m.frame.height == 7
    assert m.frame["close"][1] == base["close"][1]  # existing row kept
    again = merge_series(m.frame, incoming, "open_time", ("close",))
    assert again.added == 0 and again.frame.equals(m.frame)

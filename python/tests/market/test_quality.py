"""Data quality monitor checks (unit level; synthetic candles generated in the tests)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import polars as pl

from quantlab.contracts import to_payload
from quantlab.market.adapters.http import ApiError
from quantlab.market.candles import BatchStats
from quantlab.market.instruments import PERP_BTCUSDT, SPOT_BTCUSDT
from quantlab.market.quality import assess_candles, assess_series, grid_missing

from .conftest import synthetic_candles

S = datetime(2024, 1, 1, tzinfo=UTC)


def checks(report) -> dict[str, tuple[str, int]]:  # type: ignore[no-untyped-def]
    return {c.check: (c.status, c.observed_count) for c in report.checks}


def test_clean_series_passes() -> None:
    c = synthetic_candles(48)
    r = assess_candles(
        c,
        instrument=SPOT_BTCUSDT,
        timeframe="1h",
        start=S,
        end=S + timedelta(hours=48),
        now=S + timedelta(days=30),
    )
    assert r.status == "pass" and r.missing_count == 0 and r.expected_rows == 48
    to_payload(r)  # contract-valid


def test_missing_intervals_reported_with_gaps_and_threshold() -> None:
    c = synthetic_candles(100).filter(~pl.int_range(pl.len()).is_in([10, 11, 50]))
    r = assess_candles(
        c, instrument=SPOT_BTCUSDT, timeframe="1h", start=S, end=S + timedelta(hours=100), now=S
    )
    assert r.missing_count == 3 and r.status == "warn"
    assert [(g.start, g.end) for g in r.gaps] == [
        (S + timedelta(hours=10), S + timedelta(hours=12)),
        (S + timedelta(hours=50), S + timedelta(hours=51)),
    ]
    big = synthetic_candles(100).filter(pl.int_range(pl.len()) < 80)
    r2 = assess_candles(
        big, instrument=SPOT_BTCUSDT, timeframe="1h", start=S, end=S + timedelta(hours=100), now=S
    )
    assert r2.status == "fail" and checks(r2)["missing_intervals"] == ("fail", 20)


def test_stored_duplicates_out_of_order_and_ohlc_fail() -> None:
    c = synthetic_candles(20)
    bad = pl.concat([c, c.slice(3, 1)])  # duplicate appended at the end -> also out of order
    bad = bad.with_columns(
        pl.when(pl.int_range(pl.len()) == 5)
        .then(pl.col("low") * 0 + 1e9)
        .otherwise(pl.col("low"))
        .alias("low")
    )
    r = assess_candles(
        bad, instrument=SPOT_BTCUSDT, timeframe="1h", start=S, end=S + timedelta(hours=20), now=S
    )
    ch = checks(r)
    assert ch["duplicates"] == ("fail", 1) and ch["out_of_order"] == ("fail", 1)
    assert ch["ohlc_consistency"] == ("fail", 1) and r.status == "fail"


def test_outliers_flagged_not_removed() -> None:
    c = synthetic_candles(400)
    spike = c.with_columns(
        pl.when(pl.int_range(pl.len()) == 300)
        .then(pl.col("close") * 1.5)
        .otherwise(pl.col("close"))
        .alias("close")
    )
    spike = spike.with_columns(
        high=pl.max_horizontal("high", "close"), low=pl.min_horizontal("low", "close")
    )
    r = assess_candles(
        spike, instrument=SPOT_BTCUSDT, timeframe="1h", start=S, end=S + timedelta(hours=400), now=S
    )
    assert r.outlier_count == 2  # jump up and back down
    assert r.observed_rows == 400  # nothing removed
    out = next(x for x in r.checks if x.check == "outliers")
    assert out.examples and out.status == "pass" and out.severity == "info"  # 2/400 < 1%: flagged


def test_stale_feed_and_drift_and_batch_and_api_errors() -> None:
    c = synthetic_candles(24)
    batch = BatchStats(
        rows_received=100,
        malformed=5,
        malformed_by_reason={"unparseable": 5},
        duplicates=2,
        out_of_order=3,
        max_boundary_drift_ms=5000,
    )
    errs = [
        ApiError(S, "binance_spot_rest", "GET", "https://x/a", 503, "busy", True),
        ApiError(S, "binance_spot_rest", "GET", "https://x/b", 451, "restricted", False),
    ]
    r = assess_candles(
        c,
        instrument=SPOT_BTCUSDT,
        timeframe="1h",
        start=S,
        end=S + timedelta(hours=24),
        now=S + timedelta(hours=30),
        stale_after=timedelta(hours=2),
        batch=batch,
        api_errors=errs,
    )
    ch = checks(r)
    assert r.stale and ch["stale_feed"] == ("warn", 1)
    assert ch["timestamp_drift"] == ("warn", 1) and r.max_timestamp_drift_ms == 5000
    assert ch["malformed_rows"] == ("fail", 5) and r.malformed_count == 5  # 5% > 1%
    assert ch["source_duplicates"][1] == 2 and ch["source_out_of_order"][1] == 3
    assert ch["api_errors"] == ("warn", 2)


def test_grid_missing_with_anchor_and_point_series() -> None:
    t = pl.Series([S + timedelta(minutes=5 * i) for i in (0, 1, 2, 4, 5)]).cast(
        pl.Datetime("us", "UTC")
    )
    expected, gaps = grid_missing(t, S, S + timedelta(minutes=30), timedelta(minutes=5))
    assert expected == 6 and gaps == [(S + timedelta(minutes=15), S + timedelta(minutes=20))]
    frame = pl.DataFrame({"observed_at": t, "open_interest_base": [1.0, 1.01, 1.0, 1.02, 1.0]})
    r = assess_series(
        frame,
        instrument=PERP_BTCUSDT,
        dataset_kind="open_interest",
        time_column="observed_at",
        key=["observed_at"],
        start=S,
        end=S + timedelta(minutes=30),
        now=S,
        step=timedelta(minutes=5),
        value_column="open_interest_base",
        drift_ms=0,
        timeframe="5m",
    )
    assert r.missing_count == 1 and r.status == "fail"  # 1 of 6 > 5 %
    to_payload(r)

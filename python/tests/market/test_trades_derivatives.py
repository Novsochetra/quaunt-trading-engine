"""aggTrades (aggressor side, us vs ms, bars) and derivatives parsing (funding, OI, basis)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import polars as pl
import pytest

from quantlab.market.adapters.archive import read_zip_csv
from quantlab.market.derivatives import (
    compute_basis,
    decimal_str,
    normalize_funding,
    normalize_metrics,
)
from quantlab.market.parsing import (
    AGG_TRADE_COLUMNS,
    FUNDING_COLUMNS,
    METRICS_COLUMNS,
    json_rows_to_raw,
    read_raw_csv,
)
from quantlab.market.trades import aggregate_trade_bars, normalize_agg_trades

from .conftest import ARCHIVE, synthetic_candles

SPOT_AGG = ARCHIVE / "spot_aggTrades_BTCUSDT-2026-12-09_first150.csv"
PERP_AGG = ARCHIVE / "futures_um_aggTrades_BTCUSDT-2026-12-09_first150.csv"


def test_spot_agg_trades_microseconds_no_header_capitalised_bools() -> None:
    raw = read_raw_csv(SPOT_AGG.read_bytes(), AGG_TRADE_COLUMNS)
    assert raw.header is None and raw.frame.height == 150
    trades, stats, gaps = normalize_agg_trades(raw.frame)
    assert stats.malformed == 0 and gaps == 0 and trades.height == 150
    t0 = trades["transact_time"][0]
    assert t0 == datetime(2026, 12, 9, 0, 0, 0, 49637, tzinfo=UTC)  # us precision kept
    first = trades.row(0, named=True)
    assert first["is_buyer_maker"] is False and first["aggressor_side"] == "buy"
    assert first["is_best_match"] is True


def test_futures_agg_trades_milliseconds_with_header() -> None:
    raw = read_raw_csv(PERP_AGG.read_bytes(), AGG_TRADE_COLUMNS)
    assert raw.header is not None and raw.header[0] == "agg_trade_id"
    trades, stats, _ = normalize_agg_trades(raw.frame)
    assert trades.height == 150 and stats.malformed == 0
    assert trades["transact_time"][0] == datetime(2026, 12, 9, 0, 0, 0, 4000, tzinfo=UTC)
    assert trades["is_best_match"].null_count() == 150  # futures files have no such column


def test_trade_bars_split_aggressor_volume() -> None:
    raw = read_raw_csv(SPOT_AGG.read_bytes(), AGG_TRADE_COLUMNS)
    trades, _, _ = normalize_agg_trades(raw.frame)
    bars = aggregate_trade_bars(trades, "1h")
    assert bars.height == 1
    b = bars.row(0, named=True)
    buy = trades.filter(~pl.col("is_buyer_maker"))["quantity"].sum()
    sell = trades.filter(pl.col("is_buyer_maker"))["quantity"].sum()
    assert b["buy_volume"] == pytest.approx(buy) and b["sell_volume"] == pytest.approx(sell)
    assert b["agg_trade_count"] == 150
    assert b["trade_count"] == int((trades["last_trade_id"] - trades["first_trade_id"] + 1).sum())
    assert b["trade_flow_imbalance"] == pytest.approx((buy - sell) / (buy + sell))
    assert b["close_time"] - b["open_time"] == timedelta(hours=1)


def test_agg_trades_malformed_duplicates_and_id_gaps() -> None:
    rows = [  # SYNTHETIC rows
        [1, "10", "1", 1, 1, 1_704_067_200_000, "true"],
        [2, "10", "1", 2, 3, 1_704_067_200_100, "false"],
        [2, "10", "1", 2, 3, 1_704_067_200_100, "false"],  # duplicate
        [5, "10", "1", 6, 6, 1_704_067_200_200, "false"],  # ids 3,4 missing -> gap
        [4, "-1", "1", 5, 5, 1_704_067_200_150, "false"],  # bad price
        [6, "10", "1", 9, 7, 1_704_067_200_300, "false"],  # first > last
        [7, "10", "1", 10, 10, 1_704_067_200_400, "maybe"],  # bad bool
    ]
    trades, stats, gaps = normalize_agg_trades(json_rows_to_raw(rows, AGG_TRADE_COLUMNS))
    assert trades["agg_trade_id"].to_list() == [1, 2, 5]
    assert stats.malformed == 3 and stats.duplicates == 1 and gaps == 1


def test_funding_nominal_time_and_drift() -> None:
    zp = ARCHIVE / "futures/um/monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-2023-01.zip"
    raw = read_raw_csv(read_zip_csv(zp), FUNDING_COLUMNS)
    n = normalize_funding(raw.frame, "test")
    f = n.frame
    assert f.height == 93  # 31 days x 3
    assert f["funding_time"][0] == datetime(2023, 1, 1, tzinfo=UTC)
    assert set(f["funding_time"].dt.hour().unique().to_list()) == {0, 8, 16}
    assert (f["calc_time"] >= f["funding_time"]).all()
    assert n.drift_ms is not None and 0 < n.drift_ms < 1000  # calc_time is a few ms late
    assert f["funding_rate"][0] == pytest.approx(0.0001)


def test_metrics_open_interest_out_of_order_file() -> None:
    zp = ARCHIVE / "futures/um/daily/metrics/BTCUSDT/BTCUSDT-metrics-2026-12-09.zip"
    raw = read_raw_csv(read_zip_csv(zp), METRICS_COLUMNS)
    n = normalize_metrics(raw.frame, "test", "BTCUSDT")
    assert n.frame.height == 288 and n.frame["observed_at"].is_sorted()
    assert n.stats.out_of_order > 0  # the real file is not in time order
    assert n.drift_ms == 0
    assert n.frame["open_interest_base"].min() > 0  # type: ignore[operator]
    wrong = normalize_metrics(raw.frame, "test", "ETHUSDT")
    assert wrong.frame.height == 0 and wrong.stats.malformed_by_reason == {"wrong_symbol": 288}


def test_basis_is_point_in_time_aligned() -> None:
    spot = synthetic_candles(5)
    perp = synthetic_candles(6, seed=9).with_columns(pl.col("close") * 1.001)
    b = compute_basis(spot, perp.slice(1))  # perp missing first bar
    assert b.height == 4
    assert (b["close_time"] == spot["close_time"][1:5]).all()
    row = b.row(0, named=True)
    assert row["basis_bps"] == pytest.approx(
        (row["perp_close"] - row["spot_close"]) / row["spot_close"] * 1e4
    )


def test_decimal_str_never_uses_exponent() -> None:
    assert decimal_str(46865.01) == "46865.01"
    assert decimal_str(1e-05) == "0.00001"

"""Low-level parsing of Binance CSV/JSON payloads into raw string tables.

Facts established by probing the real archive on 2026-12-11 (and covered by recorded fixtures):

* Spot archive CSVs have **no header**; USD-M futures CSVs (klines, aggTrades, fundingRate,
  metrics, bookDepth, mark/index/premium klines) **have a header** (older futures files may not),
  so the header is detected per file, never assumed.
* Spot archive timestamps switched from **milliseconds to microseconds on 2025-01-01**
  (klines open/close time, aggTrades transact_time). Futures files and REST responses use
  milliseconds. Units are therefore detected **per value** from the magnitude
  (see :func:`epoch_unit`), which is robust to mixed files.
* Spot aggTrades booleans are ``True``/``False``; futures use ``true``/``false``.
* ``metrics`` and ``bookDepth`` use ``YYYY-MM-DD HH:MM:SS`` (UTC) text timestamps; rows of a
  daily ``metrics`` file can be out of order.

The raw table keeps every value as the exact source string plus a ``row_number`` (0-based data
row), so the raw layer preserves what was received.
"""

from __future__ import annotations

import io
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import polars as pl

KLINE_COLUMNS = (
    "open_time",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "close_time",
    "quote_volume",
    "count",
    "taker_buy_volume",
    "taker_buy_quote_volume",
    "ignore",
)
AGG_TRADE_COLUMNS = (
    "agg_trade_id",
    "price",
    "quantity",
    "first_trade_id",
    "last_trade_id",
    "transact_time",
    "is_buyer_maker",
    "is_best_match",  # spot only; null for futures
)
FUNDING_COLUMNS = ("calc_time", "funding_interval_hours", "last_funding_rate")
METRICS_COLUMNS = (
    "create_time",
    "symbol",
    "sum_open_interest",
    "sum_open_interest_value",
    "count_toptrader_long_short_ratio",
    "sum_toptrader_long_short_ratio",
    "count_long_short_ratio",
    "sum_taker_long_short_vol_ratio",
)
BOOK_DEPTH_COLUMNS = ("timestamp", "percentage", "depth", "notional")

_NUMERIC_START = re.compile(r"^\s*-?\d")

# Epoch magnitude thresholds (values for dates 1973..5138 are unambiguous).
_MS_MIN = 10**11
_US_MIN = 10**14
_NS_MIN = 10**17


def epoch_unit(value: int) -> str:
    """Infer the unit of an epoch timestamp from its magnitude: 's', 'ms', 'us' or 'ns'."""
    v = abs(value)
    if v >= _NS_MIN:
        return "ns"
    if v >= _US_MIN:
        return "us"
    if v >= _MS_MIN:
        return "ms"
    return "s"


def epoch_to_us(col: pl.Expr) -> pl.Expr:
    """Vectorised per-value unit detection: Int64 epoch (s/ms/us/ns) -> Int64 microseconds."""
    a = col.abs()
    return (
        pl.when(a >= _NS_MIN)
        .then(col // 1000)
        .when(a >= _US_MIN)
        .then(col)
        .when(a >= _MS_MIN)
        .then(col * 1000)
        .otherwise(col * 1_000_000)
    )


def epoch_unit_us(col: pl.Expr) -> pl.Expr:
    """Size in microseconds of one unit of the detected epoch unit (ns rounds up to 1 us)."""
    a = col.abs()
    return (
        pl.when(a >= _NS_MIN)
        .then(1)
        .when(a >= _US_MIN)
        .then(1)
        .when(a >= _MS_MIN)
        .then(1000)
        .otherwise(1_000_000)
    )


def us_to_datetime(col: pl.Expr) -> pl.Expr:
    return col.cast(pl.Datetime("us", "UTC"))


@dataclass(frozen=True)
class RawTable:
    """String table parsed from a CSV; ``header`` is the detected header row (or None)."""

    frame: pl.DataFrame
    header: tuple[str, ...] | None


def read_raw_csv(data: bytes, columns: Sequence[str]) -> RawTable:
    """Parse CSV bytes into a table of strings named ``columns`` (+ ``row_number``).

    Header rows are detected (first cell not numeric). Short rows are padded with null and
    surplus fields are dropped; downstream validation marks such rows malformed.
    """
    schema = {c: pl.String for c in columns}
    if not data.strip():
        return RawTable(pl.DataFrame(schema=schema).with_row_index("row_number"), None)
    df = pl.read_csv(
        io.BytesIO(data),
        has_header=False,
        infer_schema=False,
        truncate_ragged_lines=True,
        quote_char='"',
    )
    header: tuple[str, ...] | None = None
    first = df.row(0)
    if first[0] is None or not _NUMERIC_START.match(str(first[0])):
        header = tuple(str(v) for v in first if v is not None)
        df = df.slice(1)
    n = len(columns)
    if df.width >= n:
        df = df.select(df.columns[:n])
        df.columns = list(columns)
    else:
        df.columns = list(columns[: df.width])
        df = df.with_columns(pl.lit(None, pl.String).alias(c) for c in columns[df.width :])
    df = df.with_columns(pl.col(c).cast(pl.String).str.strip_chars() for c in columns)
    return RawTable(df.with_row_index("row_number").cast({"row_number": pl.Int64}), header)


def json_rows_to_raw(rows: Sequence[Sequence[Any]], columns: Sequence[str]) -> pl.DataFrame:
    """Convert REST array rows (e.g. klines) into the same raw string table shape."""
    n = len(columns)
    data: dict[str, list[str | None]] = {c: [] for c in columns}
    for row in rows:
        for i, c in enumerate(columns):
            v = row[i] if i < len(row) else None
            data[c].append(None if v is None else str(v))
    return (
        pl.DataFrame(data, schema={c: pl.String for c in columns[:n]})
        .with_row_index("row_number")
        .cast({"row_number": pl.Int64})
    )


def parse_float(col: str) -> pl.Expr:
    return pl.col(col).cast(pl.Float64, strict=False)


def parse_int(col: str) -> pl.Expr:
    return pl.col(col).cast(pl.Int64, strict=False)


def parse_bool(col: str) -> pl.Expr:
    lower = pl.col(col).str.to_lowercase()
    return pl.when(lower == "true").then(True).when(lower == "false").then(False).otherwise(None)


def parse_text_utc(col: str) -> pl.Expr:
    """``'YYYY-MM-DD HH:MM:SS'`` (UTC, as in metrics/bookDepth) -> Datetime[us, UTC]."""
    return (
        pl.col(col)
        .str.strptime(pl.Datetime("us"), "%Y-%m-%d %H:%M:%S", strict=False)
        .dt.replace_time_zone("UTC")
    )

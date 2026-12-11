"""Canonical candle frame, kline normalisation, closed-candle verification, gaps, resampling.

Canonical (normalized layer) candle schema - one row per *closed* candle, sorted, unique
``open_time``:

==================  =====================  ===================================================
column              dtype                  meaning
==================  =====================  ===================================================
open_time           Datetime[us, UTC]      candle start ``t`` (epoch-aligned to the interval)
close_time          Datetime[us, UTC]      ``t + interval`` - **exclusive** end (Binance's
                                           ``t + interval - 1 unit`` is normalised)
open/high/low/close Float64                price in quote asset (USDT)
volume              Float64                base-asset volume (BTC)
quote_volume        Float64                quote-asset volume (USDT)
trade_count         Int64                  number of trades
taker_buy_base      Float64                base volume bought by takers (aggressor = buyer)
taker_buy_quote     Float64                quote volume bought by takers
source              String                 data_sources.source_id the row came from
source_uri          String                 archive file URL or REST endpoint
ingested_at         Datetime[us, UTC]      when this row first entered the dataset
==================  =====================  ===================================================

A candle is usable only at/after ``close_time``. Rows whose ``close_time > now`` at receipt
(the in-progress candle REST returns) are **never stored**. Exact source strings are kept in
the raw layer (``raw_klines.*``), including rows rejected as malformed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import polars as pl

from quantlab.common.timeutils import ensure_utc, interval_delta, interval_ms
from quantlab.market.parsing import (
    KLINE_COLUMNS,
    epoch_to_us,
    epoch_unit_us,
    parse_float,
    parse_int,
)

CANDLE_SCHEMA_VERSION = "candles/1"
RAW_KLINE_SCHEMA_VERSION = "raw_klines/1"

UTC_US = pl.Datetime("us", "UTC")

CANDLE_SCHEMA = pl.Schema(
    {
        "open_time": UTC_US,
        "close_time": UTC_US,
        "open": pl.Float64(),
        "high": pl.Float64(),
        "low": pl.Float64(),
        "close": pl.Float64(),
        "volume": pl.Float64(),
        "quote_volume": pl.Float64(),
        "trade_count": pl.Int64(),
        "taker_buy_base": pl.Float64(),
        "taker_buy_quote": pl.Float64(),
        "source": pl.String(),
        "source_uri": pl.String(),
        "ingested_at": UTC_US,
    }
)
CANDLE_VALUE_COLUMNS = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "quote_volume",
    "trade_count",
    "taker_buy_base",
    "taker_buy_quote",
)

RAW_KLINE_SCHEMA = pl.Schema(
    {
        **{c: pl.String() for c in KLINE_COLUMNS},
        "row_number": pl.Int64(),
        "open_time_parsed": UTC_US,
        "validation_error": pl.String(),
        "source": pl.String(),
        "source_uri": pl.String(),
        "source_sha256": pl.String(),
        "retrieved_at": UTC_US,
    }
)


def empty_candles() -> pl.DataFrame:
    return pl.DataFrame(schema=CANDLE_SCHEMA)


def to_us(dt: datetime) -> int:
    d = ensure_utc(dt)
    return int(d.timestamp()) * 1_000_000 + d.microsecond


@dataclass
class BatchStats:
    """Data-quality observations made while normalising received rows."""

    rows_received: int = 0
    rows_valid: int = 0
    malformed: int = 0
    malformed_by_reason: dict[str, int] = field(default_factory=dict)
    malformed_examples: list[str] = field(default_factory=list)
    duplicates: int = 0
    duplicate_conflicts: int = 0
    out_of_order: int = 0
    unclosed_dropped: int = 0
    max_boundary_drift_ms: int | None = None

    def merge(self, other: BatchStats) -> None:
        self.rows_received += other.rows_received
        self.rows_valid += other.rows_valid
        self.malformed += other.malformed
        for k, v in other.malformed_by_reason.items():
            self.malformed_by_reason[k] = self.malformed_by_reason.get(k, 0) + v
        self.malformed_examples = (self.malformed_examples + other.malformed_examples)[:10]
        self.duplicates += other.duplicates
        self.duplicate_conflicts += other.duplicate_conflicts
        self.out_of_order += other.out_of_order
        self.unclosed_dropped += other.unclosed_dropped
        if other.max_boundary_drift_ms is not None:
            self.max_boundary_drift_ms = max(
                self.max_boundary_drift_ms or 0, other.max_boundary_drift_ms
            )

    def as_dict(self) -> dict[str, Any]:
        return {
            "rows_received": self.rows_received,
            "rows_valid": self.rows_valid,
            "malformed": self.malformed,
            "malformed_by_reason": dict(sorted(self.malformed_by_reason.items())),
            "malformed_examples": self.malformed_examples,
            "duplicates": self.duplicates,
            "duplicate_conflicts": self.duplicate_conflicts,
            "out_of_order": self.out_of_order,
            "unclosed_dropped": self.unclosed_dropped,
            "max_boundary_drift_ms": self.max_boundary_drift_ms,
        }


@dataclass(frozen=True)
class NormalizedBatch:
    candles: pl.DataFrame  # canonical, closed, unique, sorted
    raw: pl.DataFrame  # RAW_KLINE_SCHEMA rows as received (minus unclosed)
    stats: BatchStats


def record_order_stats(key_us: pl.Series, stats: BatchStats) -> None:
    """Count out-of-order rows (key smaller than a previously received key)."""
    if key_us.len() > 1:
        prev_max = key_us.cum_max().shift(1)
        stats.out_of_order += int((key_us < prev_max).sum())


def normalize_klines(
    raw: pl.DataFrame,
    interval: str,
    *,
    source: str,
    source_uri: str,
    now: datetime,
    ingested_at: datetime,
    source_sha256: str | None = None,
    retrieved_at: datetime | None = None,
    prices_positive: bool = True,
) -> NormalizedBatch:
    """Validate and normalise a raw kline table (string columns named ``KLINE_COLUMNS``).

    Rejected rows (``validation_error`` set) stay in the raw output but never reach the
    canonical frame. Checks: parseable numbers, open time aligned to the interval, Binance
    close time equal to ``open + interval - 1 unit`` (unit detected per value), OHLC
    consistency (``high >= max(open, close)``, ``low <= min(open, close)``), positive prices,
    non-negative volumes, taker volume <= volume. Unclosed candles are dropped entirely.
    ``prices_positive=False`` is used for premium-index klines (which can be negative).
    """
    iv_us = interval_ms(interval) * 1000
    now_us = to_us(now)
    stats = BatchStats(rows_received=raw.height)
    df = raw.with_columns(
        _ot=parse_int("open_time"),
        _ct=parse_int("close_time"),
        _o=parse_float("open"),
        _h=parse_float("high"),
        _l=parse_float("low"),
        _c=parse_float("close"),
        _v=parse_float("volume"),
        _qv=parse_float("quote_volume"),
        _n=parse_int("count"),
        _tb=parse_float("taker_buy_volume"),
        _tq=parse_float("taker_buy_quote_volume"),
    )
    df = df.with_columns(_ot_us=epoch_to_us(pl.col("_ot")), _ct_us=epoch_to_us(pl.col("_ct")))
    # Binance close time = open + interval - 1 unit (1 ms or 1 us). Expected exclusive end:
    df = df.with_columns(_end_us=pl.col("_ot_us") + iv_us)
    unit_gap = pl.col("_end_us") - pl.col("_ct_us")
    numeric = ["_ot", "_ct", "_o", "_h", "_l", "_c", "_v", "_qv", "_n", "_tb", "_tq"]
    reason = (
        pl.when(pl.any_horizontal(pl.col(c).is_null() for c in numeric))
        .then(pl.lit("unparseable"))
        .when(pl.col("_ot_us") % iv_us != 0)
        .then(pl.lit("misaligned_open_time"))
        .when(~unit_gap.is_in([1, 1000]))
        .then(pl.lit("close_time_boundary"))
        .when(pl.lit(prices_positive) & (pl.min_horizontal("_o", "_h", "_l", "_c") <= 0))
        .then(pl.lit("non_positive_price"))
        .when(
            (pl.col("_h") < pl.max_horizontal("_o", "_c"))
            | (pl.col("_l") > pl.min_horizontal("_o", "_c"))
        )
        .then(pl.lit("ohlc_inconsistent"))
        .when(pl.min_horizontal("_v", "_qv", "_tb", "_tq") < 0)
        .then(pl.lit("negative_volume"))
        .when(pl.col("_n") < 0)
        .then(pl.lit("negative_trade_count"))
        .when(pl.col("_tb") > pl.col("_v") * (1 + 1e-9) + 1e-12)
        .then(pl.lit("taker_volume_exceeds_volume"))
        .otherwise(None)
    )
    df = df.with_columns(validation_error=reason)
    drift = df.filter(pl.col("_ct_us").is_not_null() & pl.col("_ot_us").is_not_null()).select(
        ((pl.col("_ct_us") + epoch_unit_us(pl.col("_ct")) - pl.col("_end_us")).abs() // 1000).max()
    )
    if drift.height and drift.item() is not None:
        # 0 when the close time is exactly open + interval - 1 unit
        stats.max_boundary_drift_ms = int(drift.item())
    unclosed = pl.col("validation_error").is_null() & (pl.col("_end_us") > now_us)
    stats.unclosed_dropped = int(df.select(unclosed.sum()).item())
    df = df.filter(~unclosed)

    bad = df.filter(pl.col("validation_error").is_not_null())
    stats.malformed = bad.height
    if bad.height:
        counts = bad.group_by("validation_error").len().sort("validation_error")
        stats.malformed_by_reason = {
            str(r["validation_error"]): int(r["len"]) for r in counts.iter_rows(named=True)
        }
        stats.malformed_examples = [
            f"{source_uri}#row{r['row_number']}: {r['validation_error']}"
            for r in bad.head(5).iter_rows(named=True)
        ]

    raw_out = df.select(
        *[pl.col(c) for c in KLINE_COLUMNS],
        pl.col("row_number"),
        pl.when(pl.col("_ot_us").is_not_null())
        .then(pl.col("_ot_us"))
        .cast(UTC_US)
        .alias("open_time_parsed"),
        pl.col("validation_error"),
        pl.lit(source).alias("source"),
        pl.lit(source_uri).alias("source_uri"),
        pl.lit(source_sha256, pl.String).alias("source_sha256"),
        pl.lit(ensure_utc(retrieved_at or ingested_at)).cast(UTC_US).alias("retrieved_at"),
    )

    good = df.filter(pl.col("validation_error").is_null())
    stats.rows_valid = good.height
    record_order_stats(good["_ot_us"], stats)
    candles = good.select(
        pl.col("_ot_us").cast(UTC_US).alias("open_time"),
        pl.col("_end_us").cast(UTC_US).alias("close_time"),
        pl.col("_o").alias("open"),
        pl.col("_h").alias("high"),
        pl.col("_l").alias("low"),
        pl.col("_c").alias("close"),
        pl.col("_v").alias("volume"),
        pl.col("_qv").alias("quote_volume"),
        pl.col("_n").alias("trade_count"),
        pl.col("_tb").alias("taker_buy_base"),
        pl.col("_tq").alias("taker_buy_quote"),
        pl.lit(source).alias("source"),
        pl.lit(source_uri).alias("source_uri"),
        pl.lit(ensure_utc(ingested_at)).cast(UTC_US).alias("ingested_at"),
    )
    candles, dups, conflicts = dedupe_first(candles, "open_time", CANDLE_VALUE_COLUMNS)
    stats.duplicates += dups
    stats.duplicate_conflicts += conflicts
    return NormalizedBatch(candles.sort("open_time"), raw_out.cast(RAW_KLINE_SCHEMA), stats)


def dedupe_first(
    frame: pl.DataFrame, key: str | list[str], value_columns: tuple[str, ...] | list[str]
) -> tuple[pl.DataFrame, int, int]:
    """Keep the first row per key. Returns (frame, duplicate_rows, conflicting_duplicates)."""
    keys = [key] if isinstance(key, str) else key
    if frame.height == 0:
        return frame, 0, 0
    unique = frame.unique(subset=keys, keep="first", maintain_order=True)
    dups = frame.height - unique.height
    conflicts = 0
    if dups:
        distinct = frame.unique(subset=[*keys, *value_columns], maintain_order=True)
        conflicts = distinct.height - unique.height
    return unique, dups, conflicts


@dataclass(frozen=True)
class MergeResult:
    frame: pl.DataFrame
    added: int
    conflicts: int  # incoming rows whose key existed with different values (existing kept)
    conflict_examples: list[str]


def merge_series(
    existing: pl.DataFrame | None,
    incoming: pl.DataFrame,
    key: str | list[str],
    value_columns: tuple[str, ...] | list[str],
) -> MergeResult:
    """Append rows with new keys; existing rows are immutable (first-write wins)."""
    keys = [key] if isinstance(key, str) else key
    if existing is None or existing.height == 0:
        frame = incoming.unique(subset=keys, keep="first", maintain_order=True)
        return MergeResult(frame.sort(keys), frame.height, 0, [])
    incoming = incoming.select(existing.columns).cast(existing.schema)
    incoming = incoming.unique(subset=keys, keep="first", maintain_order=True)
    new_rows = incoming.join(existing.select(keys), on=keys, how="anti", nulls_equal=True)
    overlap = incoming.join(
        existing.select([*keys, *value_columns]),
        on=keys,
        how="inner",
        suffix="__old",
        nulls_equal=True,
    )
    differs = pl.lit(False)
    for c in value_columns:
        differs = differs | pl.col(c).ne_missing(pl.col(f"{c}__old"))
    conflicting = overlap.filter(differs)
    examples = [str({k: r[k] for k in keys}) for r in conflicting.head(5).iter_rows(named=True)]
    frame = pl.concat([existing, new_rows]).sort(keys)
    return MergeResult(frame, new_rows.height, conflicting.height, examples)


def expected_grid(start: datetime, end: datetime, interval: str) -> pl.Series:
    """All interval-aligned open times in ``[start, end)`` as a Datetime[us, UTC] series."""
    step = interval_ms(interval) * 1000
    s, e = to_us(start), to_us(end)
    first = -(-s // step) * step
    if first >= e:
        return pl.Series("open_time", [], dtype=UTC_US)
    return pl.Series("open_time", range(first, e, step), dtype=pl.Int64).cast(UTC_US)


def find_gaps(
    open_times: pl.Series, start: datetime, end: datetime, interval: str
) -> list[tuple[datetime, datetime]]:
    """Missing candle intervals in ``[start, end)`` as half-open ``(gap_start, gap_end)`` ranges."""
    grid = expected_grid(start, end, interval)
    if grid.len() == 0:
        return []
    present = pl.DataFrame({"open_time": open_times.cast(UTC_US)}).unique()
    missing = (
        pl.DataFrame({"open_time": grid})
        .join(present, on="open_time", how="anti")
        .sort("open_time")["open_time"]
    )
    if missing.len() == 0:
        return []
    step = interval_delta(interval)
    gaps: list[tuple[datetime, datetime]] = []
    run_start: datetime = missing[0]
    prev: datetime = missing[0]
    for t in missing[1:]:
        if t - prev != step:
            gaps.append((run_start, prev + step))
            run_start = t
        prev = t
    gaps.append((run_start, prev + step))
    return gaps


def resample_candles(
    candles: pl.DataFrame, source_interval: str, target_interval: str
) -> pl.DataFrame:
    """Aggregate closed candles to a coarser epoch-aligned interval (complete groups only).

    open = first open, high = max, low = min, close = last close; volumes/counts summed. A
    target candle is produced only if all ``target/source`` constituent candles exist.
    """
    ratio = interval_ms(target_interval) // interval_ms(source_interval)
    if ratio < 1 or interval_ms(target_interval) % interval_ms(source_interval):
        raise ValueError(f"cannot resample {source_interval} -> {target_interval}")
    tgt_us = interval_ms(target_interval) * 1000
    grouped = (
        candles.sort("open_time")
        .with_columns(_g=(pl.col("open_time").cast(pl.Int64) // tgt_us * tgt_us).cast(UTC_US))
        .group_by("_g", maintain_order=True)
        .agg(
            pl.col("open").first(),
            pl.col("high").max(),
            pl.col("low").min(),
            pl.col("close").last(),
            pl.col("volume").sum(),
            pl.col("quote_volume").sum(),
            pl.col("trade_count").sum(),
            pl.col("taker_buy_base").sum(),
            pl.col("taker_buy_quote").sum(),
            pl.len().alias("_n"),
        )
        .filter(pl.col("_n") == ratio)
    )
    return grouped.select(
        pl.col("_g").alias("open_time"),
        (pl.col("_g") + pl.duration(milliseconds=interval_ms(target_interval))).alias("close_time"),
        *CANDLE_VALUE_COLUMNS,
    )


def compare_candles(
    native: pl.DataFrame,
    resampled: pl.DataFrame,
    *,
    price_rel_tol: float = 1e-12,
    volume_rel_tol: float = 1e-9,
) -> pl.DataFrame:
    """Rows where a native candle disagrees with its resampled counterpart.

    Returns one row per mismatching ``open_time`` with the list of mismatching fields.
    """
    joined = native.select("open_time", *CANDLE_VALUE_COLUMNS).join(
        resampled.select("open_time", *CANDLE_VALUE_COLUMNS),
        on="open_time",
        how="inner",
        suffix="_rs",
    )
    checks: list[pl.Expr] = []
    for c in CANDLE_VALUE_COLUMNS:
        tol = price_rel_tol if c in ("open", "high", "low", "close") else volume_rel_tol
        a, b = pl.col(c).cast(pl.Float64), pl.col(f"{c}_rs").cast(pl.Float64)
        bad = (a - b).abs() > (tol * pl.max_horizontal(a.abs(), b.abs()) + 1e-12)
        checks.append(pl.when(bad).then(pl.lit(c)).otherwise(None))
    out = joined.with_columns(mismatch=pl.concat_list(checks).list.drop_nulls())
    return out.filter(pl.col("mismatch").list.len() > 0).select("open_time", "mismatch")

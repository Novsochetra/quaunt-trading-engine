"""Public, read-only data API of Engine 01 for downstream engines (research, regime, strategy,
validation).

All loaders read immutable, hash-verified dataset versions registered in ``dataset_versions``.
Pass ``version=`` to pin an exact version (record it via :func:`resolve_dataset` for
reproducibility); by default the latest version is used. Time filters are half-open
``[start, end)`` on the series' primary time column; ``as_of`` additionally keeps only rows
that were *available* at ``as_of`` (candles: ``close_time <= as_of``; funding:
``calc_time <= as_of``; open interest: ``observed_at <= as_of``).

Missing observations are never filled: gaps appear as absent rows (candles, bars) - use
:func:`quantlab.market.metrics.to_grid` to materialise them as nulls.

Instrument ids: ``'binance:spot:BTCUSDT'``, ``'binance:usdm_perp:BTCUSDT'``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import polars as pl
import psycopg

from quantlab.common.datasets import DatasetStore, StoredDataset
from quantlab.common.timeutils import ensure_utc
from quantlab.market.derivatives import KLINE_KINDS, compute_basis
from quantlab.market.instruments import check_timeframe, parse_instrument_id
from quantlab.market.metrics import compute_metrics as _compute_metrics

__all__ = [
    "DatasetNotFoundError",
    "align_asof",
    "compute_basis",
    "compute_metrics",
    "list_datasets",
    "load_agg_trade_bars",
    "load_basis",
    "load_candles",
    "load_derivative_klines",
    "load_funding",
    "load_metrics",
    "load_open_interest",
    "resolve_dataset",
]

PERP = "binance:usdm_perp:BTCUSDT"
SPOT = "binance:spot:BTCUSDT"


class DatasetNotFoundError(LookupError):
    pass


def resolve_dataset(
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    kind: str,
    instrument_id: str,
    timeframe: str | None = None,
    *,
    version: int | None = None,
) -> StoredDataset:
    """Dataset version for ``kind`` in {'candles', 'funding_rates', 'open_interest',
    'agg_trade_bars', 'market_metrics', 'mark_price_klines', 'index_price_klines',
    'premium_index_klines', 'raw_klines', ...}. ``.ref()`` gives the ``DatasetRef``."""
    inst = parse_instrument_id(instrument_id)
    suffix = timeframe
    if kind == "open_interest":
        suffix = "5m"
    elif kind == "funding_rates":
        suffix = None
    dataset_id = inst.dataset_id(kind, suffix)
    ref = store.get(conn, dataset_id, version)
    if ref is None:
        raise DatasetNotFoundError(f"{dataset_id} (version {version or 'latest'}) not found")
    return ref


def _window(  # noqa: PLR0917
    frame: pl.DataFrame,
    time_col: str,
    start: datetime | None,
    end: datetime | None,
    avail_col: str | None = None,
    as_of: datetime | None = None,
) -> pl.DataFrame:
    if start is not None:
        frame = frame.filter(pl.col(time_col) >= ensure_utc(start))
    if end is not None:
        frame = frame.filter(pl.col(time_col) < ensure_utc(end))
    if as_of is not None and avail_col is not None:
        frame = frame.filter(pl.col(avail_col) <= ensure_utc(as_of))
    return frame.sort(time_col)


def load_candles(  # noqa: PLR0917 - (conn, store, instrument, timeframe, start, end) API
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    instrument_id: str,
    timeframe: str,
    start: datetime | None = None,
    end: datetime | None = None,
    *,
    version: int | None = None,
    as_of: datetime | None = None,
) -> pl.DataFrame:
    """Closed candles with ``open_time`` in ``[start, end)``.

    Columns: open_time, close_time (exclusive), open, high, low, close, volume (base),
    quote_volume, trade_count, taker_buy_base, taker_buy_quote, source, source_uri,
    ingested_at. All times Datetime[us, UTC]; sorted, unique open_time.
    """
    check_timeframe(timeframe)
    ref = resolve_dataset(conn, store, "candles", instrument_id, timeframe, version=version)
    return _window(store.read(ref), "open_time", start, end, "close_time", as_of)


def load_metrics(  # noqa: PLR0917 - (conn, store, instrument, timeframe, start, end) API
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    instrument_id: str,
    timeframe: str,
    start: datetime | None = None,
    end: datetime | None = None,
    *,
    version: int | None = None,
    as_of: datetime | None = None,
) -> pl.DataFrame:
    """Candle metrics computed on the full stored history, then windowed.

    Computing on the full history (not the window) keeps warm-up identical across calls;
    values at a row use only bars up to that row (see :mod:`quantlab.market.metrics`).
    """
    candles = load_candles(conn, store, instrument_id, timeframe, version=version, as_of=as_of)
    return _window(_compute_metrics(candles, timeframe), "open_time", start, end)


def compute_metrics(candles: pl.DataFrame, timeframe: str) -> pl.DataFrame:
    """Pure metric computation on a canonical candle frame (re-export, see ``metrics``)."""
    return _compute_metrics(candles, timeframe)


def load_funding(
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    instrument_id: str = PERP,
    start: datetime | None = None,
    end: datetime | None = None,
    *,
    version: int | None = None,
    as_of: datetime | None = None,
) -> pl.DataFrame:
    """Funding events: funding_time (nominal, hour), calc_time (exact), funding_interval_hours,
    funding_rate (fraction per interval; longs pay shorts when > 0), source_uri."""
    ref = resolve_dataset(conn, store, "funding_rates", instrument_id, version=version)
    return _window(store.read(ref), "funding_time", start, end, "calc_time", as_of)


def load_open_interest(
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    instrument_id: str = PERP,
    start: datetime | None = None,
    end: datetime | None = None,
    *,
    version: int | None = None,
    as_of: datetime | None = None,
) -> pl.DataFrame:
    """5-minute open-interest observations: observed_at, open_interest_base (BTC),
    open_interest_quote (USDT), top_trader_ls_ratio_accounts, top_trader_ls_ratio_positions,
    ls_ratio_accounts, taker_ls_volume_ratio, source_uri."""
    ref = resolve_dataset(conn, store, "open_interest", instrument_id, version=version)
    return _window(store.read(ref), "observed_at", start, end, "observed_at", as_of)


def load_derivative_klines(  # noqa: PLR0917 - (conn, store, instrument, timeframe, start, end) API
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    kind: str,
    timeframe: str,
    start: datetime | None = None,
    end: datetime | None = None,
    *,
    instrument_id: str = PERP,
    version: int | None = None,
    as_of: datetime | None = None,
) -> pl.DataFrame:
    """Mark / index / premium-index klines (``kind`` in 'mark_price', 'index_price',
    'premium_index'); canonical candle columns (volumes are 0 for these series)."""
    if kind not in KLINE_KINDS:
        raise ValueError(f"kind must be one of {sorted(KLINE_KINDS)}")
    ref = resolve_dataset(conn, store, f"{kind}_klines", instrument_id, timeframe, version=version)
    return _window(store.read(ref), "open_time", start, end, "close_time", as_of)


def load_agg_trade_bars(  # noqa: PLR0917 - (conn, store, instrument, timeframe, start, end) API
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    instrument_id: str,
    timeframe: str,
    start: datetime | None = None,
    end: datetime | None = None,
    *,
    version: int | None = None,
    as_of: datetime | None = None,
) -> pl.DataFrame:
    """Bars from aggTrades: open_time, close_time, agg_trade_count, trade_count, buy_volume,
    sell_volume (base; buy = taker buy), buy_quote, sell_quote, vwap, trade_flow_imbalance."""
    ref = resolve_dataset(conn, store, "agg_trade_bars", instrument_id, timeframe, version=version)
    return _window(store.read(ref), "open_time", start, end, "close_time", as_of)


def load_basis(
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    timeframe: str,
    start: datetime | None = None,
    end: datetime | None = None,
    *,
    spot_instrument_id: str = SPOT,
    perp_instrument_id: str = PERP,
    as_of: datetime | None = None,
) -> pl.DataFrame:
    """Perp-minus-spot basis per bar (inner join on close_time): open_time, close_time,
    perp_close, spot_close, basis_bps."""
    spot = load_candles(conn, store, spot_instrument_id, timeframe, start, end, as_of=as_of)
    perp = load_candles(conn, store, perp_instrument_id, timeframe, start, end, as_of=as_of)
    return compute_basis(spot, perp)


def align_asof(
    bars: pl.DataFrame,
    observations: pl.DataFrame,
    *,
    bar_time: str = "close_time",
    obs_time: str,
    tolerance: timedelta | None = None,
    columns: list[str] | None = None,
    prefix: str = "",
) -> pl.DataFrame:
    """Point-in-time join: each bar gets the latest observation with ``obs_time <= bar_time``.

    Use with ``obs_time='calc_time'`` for funding and ``'observed_at'`` for open interest.
    Observations older than ``tolerance`` are treated as unavailable (null).
    """
    cols = columns or [c for c in observations.columns if c != obs_time]
    right = observations.select(
        pl.col(obs_time).alias("__obs_time"), *[pl.col(c).alias(f"{prefix}{c}") for c in cols]
    ).sort("__obs_time")
    out = bars.sort(bar_time).join_asof(
        right,
        left_on=bar_time,
        right_on="__obs_time",
        strategy="backward",
        tolerance=tolerance,
    )
    return out.rename({"__obs_time": f"{prefix}{obs_time}"})


def list_datasets(conn: psycopg.Connection[Any], prefix: str = "") -> pl.DataFrame:
    """Latest version of every registered dataset whose id starts with ``prefix``."""
    rows = conn.execute(
        """SELECT DISTINCT ON (dataset_id) dataset_id, dataset_version, layer, dataset_kind,
                  timeframe, time_start, time_end, row_count, content_hash, created_at
           FROM dataset_versions WHERE dataset_id LIKE %s
           ORDER BY dataset_id, dataset_version DESC""",
        (prefix + "%",),
    ).fetchall()
    return pl.DataFrame(rows) if rows else pl.DataFrame()

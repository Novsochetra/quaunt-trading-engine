"""Load Engine 01 datasets for regime classification (via the public ``quantlab.market.loader``).

Everything is loaded **as of** ``end`` (only rows available at ``end``: candles with
``close_time <= end``, funding with ``calc_time <= end``, open interest / book depth with
``observed_at <= end``) and from the *start of the stored history*, so warm-up and walk-forward
anchors are identical whatever window is requested. Missing optional datasets (derivatives,
order book) are reported as unavailable - never substituted.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import polars as pl
import psycopg

from quantlab.common.datasets import DatasetStore, StoredDataset
from quantlab.common.timeutils import ensure_utc
from quantlab.market import loader
from quantlab.market.instruments import parse_instrument_id
from quantlab.market.orderbook import book_depth_metrics
from quantlab.regime.features import DEFAULT_CONTEXT


@dataclass(frozen=True)
class RegimeInputs:
    instrument_id: str
    timeframe: str
    context_timeframe: str
    candles: pl.DataFrame
    context: pl.DataFrame | None  # native context candles; None -> resampled from base
    funding: pl.DataFrame | None
    open_interest: pl.DataFrame | None
    book_depth: pl.DataFrame | None  # book_depth_metrics output
    sources: list[dict[str, Any]] = field(default_factory=list)  # SourceRef payloads
    unavailable: list[str] = field(default_factory=list)


def source_ref(ref: StoredDataset) -> dict[str, Any]:
    return {
        "kind": "dataset",
        "ref": f"{ref.dataset_id}@v{ref.dataset_version}",
        "content_hash": ref.content_hash,
        "retrieved_at": None,
    }


def _perp_id(instrument_id: str) -> str:
    inst = parse_instrument_id(instrument_id)
    return f"{inst.venue}:usdm_perp:{inst.symbol}"


def _load_book_depth(
    conn: psycopg.Connection[Any], store: DatasetStore, perp_id: str, end: datetime | None
) -> tuple[pl.DataFrame | None, list[dict[str, Any]]]:
    inst = parse_instrument_id(perp_id)
    prefix = inst.dataset_id("book_depth") + "."
    listing = loader.list_datasets(conn, prefix)
    if listing.height == 0:
        return None, []
    frames: list[pl.DataFrame] = []
    refs: list[dict[str, Any]] = []
    for row in listing.sort("dataset_id").iter_rows(named=True):
        ref = store.get(conn, str(row["dataset_id"]), int(row["dataset_version"]))
        if ref is None:
            continue
        if end is not None and ref.time_start is not None and ref.time_start > ensure_utc(end):
            continue
        frames.append(store.read(ref))
        refs.append(source_ref(ref))
    if not frames:
        return None, []
    depth = pl.concat(frames)
    if end is not None:
        depth = depth.filter(pl.col("observed_at") <= ensure_utc(end))
    return book_depth_metrics(depth.sort("observed_at", "percentage")), refs


def load_inputs(
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    instrument_id: str,
    timeframe: str = "1h",
    *,
    end: datetime | None = None,
    context_timeframe: str | None = None,
    with_derivatives: bool = True,
    with_liquidity: bool = True,
) -> RegimeInputs:
    """Inputs for :func:`quantlab.regime.features.build_features` (see module docstring).

    Derivatives (funding, open interest) and order-book depth come from the USD-M perpetual of
    the same symbol. Raises :class:`quantlab.market.loader.DatasetNotFoundError` if the base
    candles are missing.
    """
    ctx_tf = context_timeframe or DEFAULT_CONTEXT[timeframe]
    sources: list[dict[str, Any]] = []
    unavailable: list[str] = []
    ref = loader.resolve_dataset(conn, store, "candles", instrument_id, timeframe)
    sources.append(source_ref(ref))
    candles = loader.load_candles(
        conn, store, instrument_id, timeframe, version=ref.dataset_version, as_of=end
    )
    context: pl.DataFrame | None = None
    try:
        cref = loader.resolve_dataset(conn, store, "candles", instrument_id, ctx_tf)
        context = loader.load_candles(
            conn, store, instrument_id, ctx_tf, version=cref.dataset_version, as_of=end
        )
        sources.append(source_ref(cref))
    except loader.DatasetNotFoundError:
        unavailable.append(f"candles {ctx_tf} (resampled from {timeframe})")
    perp = _perp_id(instrument_id)
    funding = oi = book = None
    if with_derivatives:
        try:
            fref = loader.resolve_dataset(conn, store, "funding_rates", perp)
            funding = loader.load_funding(
                conn, store, perp, version=fref.dataset_version, as_of=end
            )
            sources.append(source_ref(fref))
        except loader.DatasetNotFoundError:
            unavailable.append("funding_rates")
        try:
            oref = loader.resolve_dataset(conn, store, "open_interest", perp)
            oi = loader.load_open_interest(
                conn, store, perp, version=oref.dataset_version, as_of=end
            )
            sources.append(source_ref(oref))
        except loader.DatasetNotFoundError:
            unavailable.append("open_interest")
    if with_liquidity:
        book, brefs = _load_book_depth(conn, store, perp, end)
        if book is None:
            unavailable.append("book_depth")
        else:
            sources.append(
                {
                    "kind": "dataset",
                    "ref": f"{brefs[0]['ref']} .. {brefs[-1]['ref']} ({len(brefs)} daily datasets)",
                    "content_hash": None,
                    "retrieved_at": None,
                }
            )
    return RegimeInputs(
        instrument_id, timeframe, ctx_tf, candles, context, funding, oi, book, sources, unavailable
    )

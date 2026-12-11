"""Order book: diff-depth sequence validation, local book, metrics, snapshots, bookDepth archive.

:class:`LocalOrderBook` is the reference implementation of Binance's documented procedure for
maintaining a local book from a REST snapshot plus the ``<symbol>@depth`` diff stream. It is
pure (no I/O): feed it updates and snapshots; when it reports ``resync_required`` the caller
must fetch a new REST snapshot. The TypeScript live collector follows the same rules.

Spot (``U`` = first update id, ``u`` = final update id of an event):

1. Buffer events; fetch a snapshot. If ``snapshot.lastUpdateId < U`` of the first buffered
   event, the snapshot is too old -> fetch again.
2. Drop buffered events with ``u <= lastUpdateId``; local id := ``lastUpdateId``.
3. For each event: ``u <= local`` -> ignore (stale); ``U > local + 1`` -> **gap -> resync**;
   otherwise apply and set local := ``u``. (The first applied event therefore satisfies
   ``U <= lastUpdateId + 1 <= u``.)

USD-M futures (events also carry ``pu`` = previous event's ``u``):

1. Same buffering; drop events with ``u < lastUpdateId``.
2. The first applied event must satisfy ``U <= lastUpdateId <= u`` (else gap -> resync).
3. Every later event must have ``pu == u`` of the previously applied event (else gap -> resync).

Applying: quantities are absolute; quantity 0 removes the level (removing an absent level is
normal). Prices/quantities are kept as :class:`~decimal.Decimal` (exact).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

import polars as pl

from quantlab.common.hashing import deterministic_id
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import ensure_utc, from_ms, to_iso_z
from quantlab.contracts import from_payload
from quantlab.contracts.generated.order_book_snapshot_schema import OrderBookSnapshot
from quantlab.market.features import BOOK_BANDS_BPS
from quantlab.market.instruments import PRODUCER_VERSION, Instrument
from quantlab.market.parsing import BOOK_DEPTH_COLUMNS, parse_float, parse_text_utc

Level = tuple[Decimal, Decimal]
SyncState = Literal["awaiting_snapshot", "syncing", "in_sync", "resync_required"]


def _levels(raw: Iterable[Sequence[Any]]) -> tuple[Level, ...]:
    out: list[Level] = []
    for item in raw:
        if len(item) < 2:
            raise ValueError(f"malformed price level {item!r}")
        try:
            price, qty = Decimal(str(item[0])), Decimal(str(item[1]))
        except InvalidOperation as exc:
            raise ValueError(f"malformed price level {item!r}") from exc
        if price <= 0 or qty < 0:
            raise ValueError(f"invalid price level {item!r}")
        out.append((price, qty))
    return tuple(out)


@dataclass(frozen=True)
class DepthUpdate:
    """One diff-depth event (``depthUpdate``)."""

    first_update_id: int  # U
    final_update_id: int  # u
    bids: tuple[Level, ...]
    asks: tuple[Level, ...]
    prev_final_update_id: int | None = None  # pu (USD-M only)
    event_time: datetime | None = None  # E
    transaction_time: datetime | None = None  # T (USD-M only)
    symbol: str | None = None

    @classmethod
    def from_ws(cls, message: dict[str, Any]) -> DepthUpdate:
        """Parse a raw WebSocket message (plain or combined-stream ``{"stream", "data"}``)."""
        data = message.get("data", message)
        if data.get("e") not in (None, "depthUpdate"):
            raise ValueError(f"not a depthUpdate event: {data.get('e')!r}")
        try:
            first, final = int(data["U"]), int(data["u"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"depthUpdate missing U/u: {str(data)[:200]}") from exc
        if final < first:
            raise ValueError(f"depthUpdate with u < U: {first}..{final}")
        pu = data.get("pu")
        return cls(
            first_update_id=first,
            final_update_id=final,
            bids=_levels(data.get("b", [])),
            asks=_levels(data.get("a", [])),
            prev_final_update_id=None if pu is None else int(pu),
            event_time=from_ms(int(data["E"])) if "E" in data else None,
            transaction_time=from_ms(int(data["T"])) if "T" in data else None,
            symbol=data.get("s"),
        )


@dataclass(frozen=True)
class DepthSnapshot:
    last_update_id: int
    bids: tuple[Level, ...]
    asks: tuple[Level, ...]
    receive_time: datetime
    exchange_time: datetime | None = None

    @classmethod
    def from_rest(cls, payload: dict[str, Any], receive_time: datetime) -> DepthSnapshot:
        """Parse a REST ``depth`` response (spot or USD-M; USD-M adds ``E``/``T``)."""
        exch = payload.get("T") or payload.get("E")
        return cls(
            last_update_id=int(payload["lastUpdateId"]),
            bids=_levels(payload.get("bids", [])),
            asks=_levels(payload.get("asks", [])),
            receive_time=ensure_utc(receive_time),
            exchange_time=from_ms(int(exch)) if exch else None,
        )


@dataclass(frozen=True)
class Outcome:
    action: Literal["buffered", "ignored", "applied", "gap", "snapshot_applied", "snapshot_stale"]
    detail: str = ""


@dataclass
class LocalOrderBook:
    """Local order book maintained from a snapshot + diff updates (see module docstring)."""

    market_type: Literal["spot", "usdm_perp"]
    max_buffer: int = 100_000
    state: SyncState = "awaiting_snapshot"
    last_update_id: int | None = None
    bids: dict[Decimal, Decimal] = field(default_factory=dict)
    asks: dict[Decimal, Decimal] = field(default_factory=dict)
    buffer: list[DepthUpdate] = field(default_factory=list)
    applied: int = 0
    ignored: int = 0
    gaps: int = 0
    resyncs: int = 0
    snapshots: int = 0
    crossed: int = 0
    gap_log: list[str] = field(default_factory=list)
    _last_event_u: int | None = None
    _snapshot_id: int | None = None

    # -- event handling -------------------------------------------------------------------
    def on_update(self, ev: DepthUpdate) -> Outcome:
        if self.state in ("awaiting_snapshot", "resync_required"):
            if len(self.buffer) >= self.max_buffer:
                self.buffer.pop(0)
            self.buffer.append(ev)
            return Outcome("buffered")
        return self._process(ev)

    def _process(self, ev: DepthUpdate) -> Outcome:
        assert self.last_update_id is not None
        if self.market_type == "spot":
            if ev.final_update_id <= self.last_update_id:
                self.ignored += 1
                return Outcome("ignored", "stale (u <= local id)")
            if ev.first_update_id > self.last_update_id + 1:
                return self._gap(ev, f"U={ev.first_update_id} > local+1={self.last_update_id + 1}")
            self._apply(ev)
            self.state = "in_sync"
            return Outcome("applied")
        # USD-M futures
        if self.state == "syncing":
            snap = self._snapshot_id
            assert snap is not None
            if ev.final_update_id < snap:
                self.ignored += 1
                return Outcome("ignored", "stale (u < lastUpdateId)")
            if not (ev.first_update_id <= snap <= ev.final_update_id):
                return self._gap(ev, f"first event U={ev.first_update_id} > lastUpdateId={snap}")
            self._apply(ev)
            self.state = "in_sync"
            return Outcome("applied")
        if ev.prev_final_update_id != self._last_event_u:
            if ev.final_update_id <= (self._last_event_u or 0):
                self.ignored += 1  # replayed/duplicate older event
                return Outcome("ignored", "duplicate or replayed event")
            return self._gap(ev, f"pu={ev.prev_final_update_id} != previous u={self._last_event_u}")
        self._apply(ev)
        return Outcome("applied")

    def _apply(self, ev: DepthUpdate) -> None:
        for side, levels in ((self.bids, ev.bids), (self.asks, ev.asks)):
            for price, qty in levels:
                if qty == 0:
                    side.pop(price, None)
                else:
                    side[price] = qty
        self.last_update_id = ev.final_update_id
        self._last_event_u = ev.final_update_id
        self.applied += 1
        bb, ba = self.best_bid(), self.best_ask()
        if bb is not None and ba is not None and bb[0] >= ba[0]:
            self.crossed += 1

    def _gap(self, ev: DepthUpdate, why: str) -> Outcome:
        self.gaps += 1
        self.gap_log.append(why)
        self.state = "resync_required"
        self.bids.clear()
        self.asks.clear()
        self.last_update_id = None
        self._last_event_u = None
        self.buffer = [ev]
        return Outcome("gap", why)

    def on_snapshot(self, snap: DepthSnapshot) -> Outcome:
        """Apply a REST snapshot and replay buffered events."""
        if self.buffer and snap.last_update_id < self.buffer[0].first_update_id:
            return Outcome("snapshot_stale", "snapshot older than first buffered event; refetch")
        if self.snapshots > 0:
            self.resyncs += 1
        self.snapshots += 1
        self.bids = {p: q for p, q in snap.bids if q > 0}
        self.asks = {p: q for p, q in snap.asks if q > 0}
        self.last_update_id = snap.last_update_id
        self._snapshot_id = snap.last_update_id
        self._last_event_u = None
        self.state = "syncing" if self.market_type == "usdm_perp" else "in_sync"
        pending, self.buffer = self.buffer, []
        for ev in pending:
            if self.needs_resync:
                self.buffer.append(ev)
                continue
            self._process(ev)
        if self.needs_resync:
            return Outcome("gap", self.gap_log[-1])
        return Outcome("snapshot_applied")

    # -- views ----------------------------------------------------------------------------
    def best_bid(self) -> Level | None:
        if not self.bids:
            return None
        p = max(self.bids)
        return p, self.bids[p]

    def best_ask(self) -> Level | None:
        if not self.asks:
            return None
        p = min(self.asks)
        return p, self.asks[p]

    def top(self, depth: int) -> tuple[list[Level], list[Level]]:
        bids = sorted(self.bids.items(), key=lambda x: -x[0])[:depth]
        asks = sorted(self.asks.items(), key=lambda x: x[0])[:depth]
        return bids, asks

    @property
    def needs_resync(self) -> bool:
        return self.state == "resync_required"

    @property
    def usable(self) -> bool:
        return self.state == "in_sync"

    def sequence_status(self) -> Literal["in_sync", "resynced", "gap_detected"]:
        if self.state != "in_sync":
            return "gap_detected"
        return "resynced" if self.resyncs else "in_sync"


# -- metrics --------------------------------------------------------------------------------
def book_metrics(
    bids: Sequence[Level], asks: Sequence[Level], bands_bps: Sequence[int] = BOOK_BANDS_BPS
) -> dict[str, float | None]:
    """Spread, mid, banded depth and imbalance (feature specs in :mod:`.features`)."""
    out: dict[str, float | None] = {"mid_price": None, "spread_bps": None}
    for b in bands_bps:
        out[f"depth_imbalance_{b}bps"] = None
        out[f"depth_notional_{b}bps"] = None
    if not bids or not asks:
        return out
    best_bid = max(p for p, _ in bids)
    best_ask = min(p for p, _ in asks)
    if best_bid >= best_ask:
        return out  # crossed/locked book: metrics unavailable
    mid = (best_bid + best_ask) / 2
    out["mid_price"] = float(mid)
    out["spread_bps"] = float((best_ask - best_bid) / mid * 10_000)
    for b in bands_bps:
        lo = mid * (1 - Decimal(b) / 10_000)
        hi = mid * (1 + Decimal(b) / 10_000)
        bid_n = sum((p * q for p, q in bids if p >= lo), Decimal(0))
        ask_n = sum((p * q for p, q in asks if p <= hi), Decimal(0))
        total = bid_n + ask_n
        out[f"depth_notional_{b}bps"] = float(total)
        out[f"depth_imbalance_{b}bps"] = float((bid_n - ask_n) / total) if total > 0 else None
    return out


def _fmt(d: Decimal) -> str:
    s = format(d, "f")
    return s


def snapshot_contract(
    *,
    instrument: Instrument,
    bids: Sequence[Level],
    asks: Sequence[Level],
    last_update_id: int,
    receive_time: datetime,
    exchange_time: datetime | None,
    depth_limit: int,
    sequence_status: Literal["in_sync", "resynced", "gap_detected"],
    sampling_interval_ms: int | None,
    source: str,
) -> OrderBookSnapshot:
    """Build an ``OrderBookSnapshot`` (best levels first, exact decimal strings)."""
    sb = sorted(bids, key=lambda x: -x[0])[:depth_limit]
    sa = sorted(asks, key=lambda x: x[0])[:depth_limit]
    payload = {
        "schema_version": "1.0.0",
        "snapshot_id": deterministic_id(
            "obs", instrument.instrument_id, last_update_id, to_iso_z(receive_time), depth_limit
        ),
        "instrument": instrument.ref(),
        "exchange_time": to_iso_z(exchange_time) if exchange_time else None,
        "receive_time": to_iso_z(receive_time),
        "last_update_id": last_update_id,
        "depth_limit": depth_limit,
        "bids": [[_fmt(p), _fmt(q)] for p, q in sb],
        "asks": [[_fmt(p), _fmt(q)] for p, q in sa],
        "sequence_status": sequence_status,
        "sampling_interval_ms": sampling_interval_ms,
        "provenance": provenance(
            "engine01.market.orderbook",
            PRODUCER_VERSION,
            sources=[
                {"kind": "api_endpoint", "ref": source, "retrieved_at": to_iso_z(receive_time)}
            ],
        ),
    }
    return from_payload(OrderBookSnapshot, payload)


# -- bookDepth archive (USD-M) ------------------------------------------------------------------
BOOK_DEPTH_SCHEMA_VERSION = "book_depth/1"


def normalize_book_depth(raw: pl.DataFrame) -> tuple[pl.DataFrame, int]:
    """Raw bookDepth strings -> (observed_at, percentage, depth_base, notional_quote).

    ``percentage`` is the signed distance from the reference price in percent (negative = bid
    side), ``depth``/``notional`` are cumulative base quantity / quote notional up to it.
    Returns (frame, malformed_count).
    """
    df = raw.select(
        parse_text_utc("timestamp").alias("observed_at"),
        parse_float("percentage").alias("percentage"),
        parse_float("depth").alias("depth_base"),
        parse_float("notional").alias("notional_quote"),
    )
    ok = df.filter(
        pl.all_horizontal(pl.all().is_not_null())
        & (pl.col("depth_base") >= 0)
        & (pl.col("notional_quote") >= 0)
    )
    ok = ok.unique(subset=["observed_at", "percentage"], keep="first", maintain_order=True)
    return ok.sort(["observed_at", "percentage"]), df.height - ok.height


def book_depth_metrics(depth: pl.DataFrame) -> pl.DataFrame:
    """Per observation: bid/ask notional within 1% and 5%, imbalance at 1% (and 5%)."""

    def side(pct: float) -> pl.Expr:
        return (
            pl.col("notional_quote")
            .filter((pl.col("percentage") - pct).abs() < 1e-9)
            .first()
            .alias(f"notional_{'m' if pct < 0 else 'p'}{abs(int(pct))}pct")
        )

    agg = depth.group_by("observed_at", maintain_order=True).agg(
        side(-1.0), side(1.0), side(-5.0), side(5.0)
    )
    return agg.with_columns(
        book_depth_imbalance_1pct=(pl.col("notional_m1pct") - pl.col("notional_p1pct"))
        / (pl.col("notional_m1pct") + pl.col("notional_p1pct")),
        book_depth_imbalance_5pct=(pl.col("notional_m5pct") - pl.col("notional_p5pct"))
        / (pl.col("notional_m5pct") + pl.col("notional_p5pct")),
    ).sort("observed_at")


def book_depth_columns() -> tuple[str, ...]:
    return BOOK_DEPTH_COLUMNS


def day_range(start: datetime, end: datetime) -> list[date]:
    s, e = ensure_utc(start).date(), ensure_utc(end)
    out = []
    d = s
    while datetime(d.year, d.month, d.day, tzinfo=e.tzinfo) < e:
        out.append(d)
        d += timedelta(days=1)
    return out

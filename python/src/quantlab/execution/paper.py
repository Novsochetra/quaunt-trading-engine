"""``PaperExchange``: a simulated venue backed by the Engine 05 simulator (``quantlab.sim``).

It plays the role of the exchange in paper mode and keeps its own state in the append-only
``paper_venue_ledger`` table, committed on its own connection (like a real venue, it is NOT part
of the journal's transactions - so crash windows between "venue accepted" and "journal recorded"
really exist and are handled by the order manager's recovery).

Fill model = the backtest's, by construction: on every closed bar :meth:`PaperExchange.advance`
rebuilds a :class:`quantlab.sim.Simulator` from the ledger (portfolio from past fills and
funding, working orders, last bar) and calls ``Simulator.process_bar`` - the same code the
event-driven backtest runs:

* funding due in ``(previous bar open, this bar open]`` is charged at this bar's open
  (perpetuals, ``include_funding``), at the real funding timestamps supplied by the caller;
* market orders submitted after the previous bar closed fill at **this bar's open** +/-
  slippage (taker fee). Latency assumption: an order decided at bar close ``T`` reaches the
  venue at ``T + latency``; it is priced at the next bar's open (as in backtests) and the
  latency is recorded, not priced (the slippage model is meant to cover it);
* protective stop / take-profit orders are attached at the entry fill (``stop_distance``) and
  evaluated intrabar with the simulator's worst-case rules;
* lot / tick rounding and exchange minimums come from the :class:`~quantlab.sim.InstrumentSpec`.

Only ``market`` orders can be submitted by clients (plus venue-attached brackets).
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, cast

import psycopg
from psycopg.types.json import Jsonb

from quantlab.common.db import connect
from quantlab.common.timeutils import ensure_utc, parse_utc, to_iso_z, to_ms
from quantlab.execution.venue import (
    OrderIntent,
    OrderStatus,
    Purpose,
    Side,
    VenueAccount,
    VenueError,
    VenueFill,
    VenueFunding,
    VenueOrder,
)
from quantlab.sim import (
    Bar,
    CostModel,
    Fill,
    FundingEvent,
    InstrumentSpec,
    MarketContext,
    Order,
    Simulator,
)

ZERO = Decimal(0)


def _d(x: Any) -> Decimal | None:
    return None if x is None else Decimal(str(x))


def _s(x: Decimal | None) -> str | None:
    return None if x is None else format(x, "f")


class _RecordingSimulator(Simulator):
    """Simulator that remembers the protective orders it attaches (venue-created orders)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.created: list[Order] = []

    def _attach_brackets(self, fill: Fill, source: Order, bar: Bar, *, intrabar: bool) -> None:
        before = {id(o) for o in self.orders}
        super()._attach_brackets(fill, source, bar, intrabar=intrabar)
        self.created.extend(o for o in self.orders if id(o) not in before)


@dataclass
class _OrderState:
    seq: int
    payload: dict[str, Any]
    accepted: bool
    reject_reason: str | None = None
    terminated: dict[str, Any] | None = None
    fills: list[VenueFill] = field(default_factory=list)


@dataclass
class _Ledger:
    orders: dict[str, _OrderState]
    fills: list[tuple[int, VenueFill]]
    funding: list[VenueFunding]
    last_bar: Bar | None


def _bar_payload(bar: Bar) -> dict[str, Any]:
    return {
        "open_time": to_iso_z(bar.open_time),
        "close_time": to_iso_z(bar.close_time),
        "open": _s(bar.open),
        "high": _s(bar.high),
        "low": _s(bar.low),
        "close": _s(bar.close),
    }


def _bar_from(p: dict[str, Any]) -> Bar:
    return Bar(
        parse_utc(p["open_time"]),
        parse_utc(p["close_time"]),
        Decimal(p["open"]),
        Decimal(p["high"]),
        Decimal(p["low"]),
        Decimal(p["close"]),
    )


def _fill_payload(f: Fill, fill_id: str) -> dict[str, Any]:
    return {
        "venue_fill_id": fill_id,
        "side": f.side,
        "quantity": _s(f.qty),
        "price": _s(f.price),
        "reference_price": _s(f.reference_price),
        "fee": _s(f.fee),
        "liquidity": f.liquidity,
        "slippage_cost": _s(f.slippage_cost),
        "slippage_bps": f.slippage_bps,
        "filled_at": to_iso_z(f.time),
    }


class PaperExchange:
    """Simulated venue for one paper account (``account_id`` = the execution session)."""

    def __init__(
        self,
        database_url: str,
        account_id: str,
        spec: InstrumentSpec,
        costs: CostModel,
        initial_cash: Decimal,
        *,
        fee_asset: str = "USDT",
        bar_seconds: float = 3600.0,
    ) -> None:
        self._url = database_url
        self._account = account_id
        self.spec = spec
        self.costs = costs
        self.initial_cash = initial_cash
        self.fee_asset = fee_asset
        self.bar_seconds = bar_seconds
        self._conn: psycopg.Connection[dict[str, Any]] | None = None
        self._tag = hashlib.sha256(account_id.encode()).hexdigest()[:8]

    # ---- ExchangeAdapter -----------------------------------------------------------------
    @property
    def mode(self) -> Literal["paper"]:
        return "paper"

    @property
    def account_id(self) -> str:
        return self._account

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def ping(self) -> bool:
        try:
            self._db().execute("SELECT 1")
        except psycopg.Error:
            self.close()
            return False
        return True

    def submit(self, intent: OrderIntent) -> VenueOrder:
        if intent.instrument_id != self.spec.instrument_id:
            raise VenueError(f"paper venue trades {self.spec.instrument_id} only")
        conn = self._db()
        with conn.transaction():
            self._lock(conn)
            led = self._load(conn)
            if intent.client_order_id in led.orders:  # idempotent: duplicate client order id
                return self._venue_order(intent.client_order_id, led.orders[intent.client_order_id])
            payload: dict[str, Any] = {
                "instrument_id": intent.instrument_id,
                "side": intent.side,
                "quantity": _s(intent.quantity),
                "order_type": intent.order_type,
                "purpose": intent.purpose,
                "reduce_only": intent.reduce_only,
                "reason": intent.reason,
                "stop_distance": _s(intent.stop_distance),
                "take_profit_distance": _s(intent.take_profit_distance),
                "stop_price": None,
                "limit_price": None,
                "parent_client_order_id": None,
                "tags": {},
                "submitted_at": to_iso_z(intent.submitted_at),
            }
            reason = self._reject_reason(intent, led)
            if reason is not None:
                payload["reject_reason"] = reason
            self._append(
                conn,
                "order_rejected" if reason else "order_accepted",
                intent.client_order_id,
                intent.submitted_at,
                payload,
            )
            led = self._load(conn)
        return self._venue_order(intent.client_order_id, led.orders[intent.client_order_id])

    def get_order(self, client_order_id: str) -> VenueOrder | None:
        led = self._read()
        st = led.orders.get(client_order_id)
        return None if st is None else self._venue_order(client_order_id, st)

    def cancel(self, client_order_id: str, at: datetime) -> VenueOrder | None:
        conn = self._db()
        with conn.transaction():
            self._lock(conn)
            led = self._load(conn)
            st = led.orders.get(client_order_id)
            if st is None:
                return None
            if st.accepted and st.terminated is None and not st.fills:
                self._append(
                    conn,
                    "order_terminated",
                    client_order_id,
                    at,
                    {"status": "cancelled", "reason": "cancelled by client"},
                )
                led = self._load(conn)
        return self._venue_order(client_order_id, led.orders[client_order_id])

    def orders(self) -> list[VenueOrder]:
        led = self._read()
        return [
            self._venue_order(cid, st)
            for cid, st in sorted(led.orders.items(), key=lambda kv: kv[1].seq)
        ]

    def funding(self) -> list[VenueFunding]:
        return list(self._read().funding)

    def account(self) -> VenueAccount:
        led = self._read()
        position = ZERO
        cash = self.initial_cash
        for _, f in led.fills:
            signed = f.quantity if f.side == "buy" else -f.quantity
            position += signed
            cash -= signed * f.price + f.fee
        for fu in led.funding:
            cash -= fu.amount_quote
        open_ids = frozenset(
            cid for cid, st in led.orders.items() if st.accepted and self._working(st)
        )
        return VenueAccount({self.spec.instrument_id: position}, cash, open_ids)

    # ---- paper-only: market progress -------------------------------------------------------
    def last_bar(self) -> Bar | None:
        return self._read().last_bar

    def advance(
        self,
        bar: Bar,
        ctx: MarketContext | None,
        funding: Sequence[FundingEvent] = (),
    ) -> list[VenueFill]:
        """Process one closed bar (idempotent per bar). ``ctx`` = decision-time slippage inputs
        of the previous closed bar; ``funding`` = funding events due at or before this bar's
        open (only those after the previous processed bar's open are applied)."""
        conn = self._db()
        with conn.transaction():
            self._lock(conn)
            done = conn.execute(
                "SELECT 1 FROM paper_venue_ledger WHERE account_id=%s AND event_type='bar' "
                "AND event_time=%s",
                (self._account, bar.open_time),
            ).fetchone()
            if done is not None:
                return []
            led = self._load(conn)
            if led.last_bar is not None and bar.open_time < led.last_bar.close_time:
                raise VenueError(f"bar {bar.open_time} precedes the last processed bar")
            sim = self._rebuild(led, bar)
            prev_open = None if led.last_bar is None else led.last_bar.open_time
            if self.spec.is_perpetual:
                for ev in sorted(funding, key=lambda e: e.time):
                    if ev.time > bar.open_time or (prev_open is not None and ev.time <= prev_open):
                        continue
                    pos = sim.portfolio.position
                    paid = sim.portfolio.apply_funding(bar.open, ev.rate)
                    if pos != 0:
                        self._append(
                            conn,
                            "funding",
                            None,
                            ev.time,
                            {
                                "rate": _s(ev.rate),
                                "position_qty": _s(pos),
                                "price": _s(bar.open),
                                "amount_quote": _s(paid),
                            },
                        )
            working_before = {o.order_id: o for o in sim.orders}
            fills = sim.process_bar(bar, ctx, ())
            created = {o.order_id: o for o in sim.created}
            written: set[str] = set()
            filled_ids: set[str] = set()
            for f in fills:
                if f.order_id in created and f.order_id not in written:
                    self._accept_bracket(conn, created[f.order_id])
                    written.add(f.order_id)
                self._append(conn, "fill", f.order_id, f.time, _fill_payload(f, f"{f.order_id}:1"))
                filled_ids.add(f.order_id)
                for oid, o in created.items():
                    if o.signal_id == f.order_id and oid not in written:
                        self._accept_bracket(conn, o)
                        written.add(oid)
            for oid, o in created.items():
                if oid not in written:
                    self._accept_bracket(conn, o)
            still = {o.order_id for o in sim.orders}
            rejected = {
                m.split(":", 1)[0]: m.split(":", 1)[1].strip() for m in sim.stats.rejected_orders
            }
            for oid, o in {**working_before, **created}.items():
                if oid in still:
                    continue
                st = led.orders.get(oid)
                qty = o.qty if st is None else Decimal(st.payload["quantity"])
                filled = sum((f.qty for f in fills if f.order_id == oid), start=ZERO) + sum(
                    (vf.quantity for vf in (st.fills if st else [])), start=ZERO
                )
                if oid in filled_ids and filled >= qty:
                    continue
                if oid in rejected:
                    status, reason = "rejected", rejected[oid]
                elif oid in filled_ids:
                    status, reason = "cancelled", "remaining quantity cancelled (reduce-only cap)"
                elif o.reduce_only:
                    status, reason = "cancelled", "reduce-only order cancelled: no position"
                else:
                    status, reason = "cancelled", "cancelled by venue"
                self._append(
                    conn,
                    "order_terminated",
                    oid,
                    bar.open_time if o.order_type == "market" else bar.close_time,
                    {"status": status, "reason": reason},
                )
            self._append(conn, "bar", None, bar.open_time, _bar_payload(bar))
            led = self._load(conn)
        return [vf for _, vf in led.fills if vf.client_order_id in filled_ids]

    # ---- internals -------------------------------------------------------------------------
    def _db(self) -> psycopg.Connection[dict[str, Any]]:
        if self._conn is None or self._conn.closed:
            self._conn = cast(
                "psycopg.Connection[dict[str, Any]]", connect(self._url, autocommit=True)
            )
        return self._conn

    def _lock(self, conn: psycopg.Connection[Any]) -> None:
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"paper_venue:{self._account}",)
        )

    def _append(
        self,
        conn: psycopg.Connection[Any],
        event_type: str,
        client_order_id: str | None,
        at: datetime,
        payload: dict[str, Any],
    ) -> None:
        conn.execute(
            """INSERT INTO paper_venue_ledger (account_id, event_type, client_order_id,
                   event_time, payload) VALUES (%s, %s, %s, %s, %s)""",
            (self._account, event_type, client_order_id, ensure_utc(at), Jsonb(payload)),
        )

    def _accept_bracket(self, conn: psycopg.Connection[Any], o: Order) -> None:
        self._append(
            conn,
            "order_accepted",
            o.order_id,
            o.submitted_at,
            {
                "instrument_id": self.spec.instrument_id,
                "side": o.side,
                "quantity": _s(o.qty),
                "order_type": o.order_type,
                "purpose": o.purpose,
                "reduce_only": o.reduce_only,
                "reason": o.reason,
                "stop_distance": None,
                "take_profit_distance": None,
                "stop_price": _s(o.stop_price),
                "limit_price": _s(o.limit_price),
                "parent_client_order_id": o.signal_id,
                "tags": dict(o.tags),
                "submitted_at": to_iso_z(o.submitted_at),
            },
        )

    def _read(self) -> _Ledger:
        conn = self._db()
        with conn.transaction():
            return self._load(conn)

    def _load(self, conn: psycopg.Connection[Any]) -> _Ledger:
        rows = conn.execute(
            """SELECT seq, event_type, client_order_id, event_time, payload
               FROM paper_venue_ledger WHERE account_id=%s AND event_type <> 'bar'
               ORDER BY seq""",
            (self._account,),
        ).fetchall()
        orders: dict[str, _OrderState] = {}
        fills: list[tuple[int, VenueFill]] = []
        funding: list[VenueFunding] = []
        for r in rows:
            et, cid, p, seq = r["event_type"], r["client_order_id"], r["payload"], int(r["seq"])
            if et in ("order_accepted", "order_rejected"):
                orders[cid] = _OrderState(seq, p, et == "order_accepted", p.get("reject_reason"))
            elif et == "order_terminated":
                orders[cid].terminated = p
            elif et == "fill":
                vf = VenueFill(
                    venue_fill_id=p["venue_fill_id"],
                    client_order_id=cid,
                    sequence=seq,
                    side=p["side"],
                    quantity=Decimal(p["quantity"]),
                    price=Decimal(p["price"]),
                    reference_price=Decimal(p["reference_price"]),
                    fee=Decimal(p["fee"]),
                    fee_asset=self.fee_asset,
                    liquidity=p["liquidity"],
                    slippage_cost=Decimal(p["slippage_cost"]),
                    slippage_bps=float(p["slippage_bps"]),
                    filled_at=parse_utc(p["filled_at"]),
                )
                orders[cid].fills.append(vf)
                fills.append((seq, vf))
            elif et == "funding":
                funding.append(
                    VenueFunding(
                        funding_time=r["event_time"],
                        sequence=seq,
                        rate=Decimal(p["rate"]),
                        position_qty=Decimal(p["position_qty"]),
                        price=Decimal(p["price"]),
                        amount_quote=Decimal(p["amount_quote"]),
                    )
                )
        bar_row = conn.execute(
            """SELECT payload FROM paper_venue_ledger WHERE account_id=%s AND event_type='bar'
               ORDER BY seq DESC LIMIT 1""",
            (self._account,),
        ).fetchone()
        return _Ledger(
            orders, fills, funding, None if bar_row is None else _bar_from(bar_row["payload"])
        )

    @staticmethod
    def _working(st: _OrderState) -> bool:
        if not st.accepted or st.terminated is not None:
            return False
        filled = sum((f.quantity for f in st.fills), start=ZERO)
        return filled < Decimal(st.payload["quantity"])

    def _reject_reason(self, intent: OrderIntent, led: _Ledger) -> str | None:
        if intent.order_type != "market":
            return "paper venue accepts market orders only"
        if intent.quantity <= 0:
            return "quantity must be > 0"
        position = sum(
            ((f.quantity if f.side == "buy" else -f.quantity) for _, f in led.fills), start=ZERO
        )
        if (
            intent.side == "sell"
            and not intent.reduce_only
            and not self.spec.shortable
            and position - intent.quantity < 0
        ):
            return f"{self.spec.instrument_id} cannot be sold short"
        return None

    def _sim_order(self, cid: str, st: _OrderState) -> Order:
        p = st.payload
        parent = p.get("parent_client_order_id")
        return Order(
            order_id=cid,
            side=cast(Side, p["side"]),
            qty=Decimal(p["quantity"]),
            order_type=p["order_type"],
            purpose=p["purpose"],
            submitted_at=parse_utc(p["submitted_at"]),
            limit_price=_d(p.get("limit_price")),
            stop_price=_d(p.get("stop_price")),
            reduce_only=bool(p["reduce_only"]),
            reason=str(p.get("reason") or "signal"),
            signal_id=parent if parent else cid,
            stop_distance=_d(p.get("stop_distance")),
            take_profit_distance=_d(p.get("take_profit_distance")),
            tags=dict(p.get("tags") or {}),
        )

    def _rebuild(self, led: _Ledger, bar: Bar) -> _RecordingSimulator:
        prefix = f"pb-{self._tag}-{to_ms(bar.open_time)}-"
        sim = _RecordingSimulator(self.spec, self.costs, self.initial_cash, order_id_prefix=prefix)
        events: list[tuple[int, Fill | VenueFunding]] = []
        for seq, vf in led.fills:
            st = led.orders[vf.client_order_id]
            events.append(
                (
                    seq,
                    Fill(
                        order_id=vf.client_order_id,
                        time=vf.filled_at,
                        side=vf.side,
                        qty=vf.quantity,
                        price=vf.price,
                        reference_price=vf.reference_price,
                        liquidity=vf.liquidity,
                        fee=vf.fee,
                        slippage_cost=vf.slippage_cost,
                        slippage_bps=vf.slippage_bps,
                        purpose=st.payload["purpose"],
                        reason=str(st.payload.get("reason") or "signal"),
                        signal_id=st.payload.get("parent_client_order_id") or vf.client_order_id,
                    ),
                )
            )
        events.extend((fu.sequence, fu) for fu in led.funding)
        for _, ev in sorted(events, key=lambda e: e[0]):
            if isinstance(ev, Fill):
                sim.portfolio.apply_fill(ev, self.bar_seconds)
            else:
                sim.portfolio.apply_funding(ev.price, ev.rate)
        sim.orders = [
            self._sim_order(cid, st)
            for cid, st in sorted(led.orders.items(), key=lambda kv: kv[1].seq)
            if self._working(st)
        ]
        sim.last_bar = led.last_bar
        return sim

    def _venue_order(self, cid: str, st: _OrderState) -> VenueOrder:
        p = st.payload
        qty = Decimal(p["quantity"])
        filled = sum((f.quantity for f in st.fills), start=ZERO)
        avg = sum((f.quantity * f.price for f in st.fills), start=ZERO) / filled if filled else None
        status: OrderStatus
        reject_reason = st.reject_reason
        if not st.accepted:
            status = "rejected"
        elif filled >= qty:
            status = "filled"
        elif st.terminated is not None:
            status = cast(OrderStatus, st.terminated["status"])
            reject_reason = st.terminated.get("reason")
        elif filled > 0:
            status = "partially_filled"
        else:
            status = "submitted"
        return VenueOrder(
            client_order_id=cid,
            exchange_order_id=f"paper-{st.seq}",
            instrument_id=str(p["instrument_id"]),
            side=cast(Side, p["side"]),
            order_type=p["order_type"],
            purpose=cast(Purpose, p["purpose"]),
            quantity=qty,
            reduce_only=bool(p["reduce_only"]),
            status=status,
            filled_quantity=filled,
            avg_fill_price=avg,
            stop_price=_d(p.get("stop_price")),
            limit_price=_d(p.get("limit_price")),
            parent_client_order_id=p.get("parent_client_order_id"),
            reason=str(p.get("reason") or "signal"),
            reject_reason=reject_reason,
            accepted_at=parse_utc(p["submitted_at"]),
            fills=tuple(st.fills),
        )

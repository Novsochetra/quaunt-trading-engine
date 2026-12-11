"""Order Manager: idempotent submission, safe retry / timeout handling, venue synchronisation.

Protocol (each numbered step is durable before the next one starts):

1. The approved request and the order (status ``new``) are committed in one transaction. The
   ``client_order_id`` is derived deterministically from the session + signal + purpose, and is
   UNIQUE in the database: re-submitting returns the existing order, never a second one.
2. The order is sent to the venue (which is idempotent on the client order id).
3. The venue's answer is committed (``submitted`` / ``filled`` / ``rejected`` ...).

Timeouts: an unanswered submit has an UNKNOWN outcome. The manager then asks the venue for the
client order id; if the venue has it, it is adopted, otherwise the submit is repeated (safe,
because the venue de-duplicates by client order id). After ``max_attempts`` the order stays
``new`` and a critical event is recorded; :meth:`OrderManager.recover` (run at the start of every
cycle, e.g. after a crash) resolves it the same way. Definitive venue refusals -> ``rejected``.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from decimal import Decimal
from typing import Any

import psycopg

from quantlab.common.hashing import deterministic_id
from quantlab.execution import journal
from quantlab.execution.journal import OrderRow, Session
from quantlab.execution.venue import (
    ExchangeAdapter,
    OrderIntent,
    VenueError,
    VenueOrder,
    VenueTimeoutError,
)


def client_order_id(session_id: str, signal_key: str, purpose: str) -> str:
    """Deterministic client order id (<= 36 chars, Binance ``newClientOrderId`` alphabet)."""
    h = hashlib.sha256(f"{session_id}|{signal_key}|{purpose}".encode()).hexdigest()
    return f"ql{h[:32]}"


def order_id_for(cid: str) -> str:
    return deterministic_id("ord", cid)


class OrderManager:
    def __init__(
        self,
        conn: psycopg.Connection[Any],
        venue: ExchangeAdapter,
        session: Session,
        *,
        max_attempts: int = 3,
    ) -> None:
        if venue.mode != session.mode:
            raise ValueError(f"{venue.mode} venue cannot serve a {session.mode} session")
        self.conn = conn
        self.venue = venue
        self.session = session
        self.max_attempts = max_attempts

    # ---- submission ----------------------------------------------------------------------
    def place(self, request_id: str, intent: OrderIntent, at: datetime) -> OrderRow:
        """Create (idempotently) and send the order of an approved, persisted request."""
        with self.conn.transaction():
            order, _created = journal.insert_order(
                self.conn,
                order_id=order_id_for(intent.client_order_id),
                client_order_id=intent.client_order_id,
                request_id=request_id,
                session_id=self.session.session_id,
                mode=self.session.mode,
                purpose=intent.purpose,
                side=intent.side,
                order_type=intent.order_type,
                quantity=intent.quantity,
                reduce_only=intent.reduce_only,
                at=at,
            )
        if order.status != "new":
            return order  # already sent before: never re-submit a known order
        return self.send(order, intent, at)

    def send(self, order: OrderRow, intent: OrderIntent, at: datetime) -> OrderRow:
        """Send a journaled order (status ``new``) with timeout-safe retries."""
        if order.status != "new":
            return order
        attempts = order.submit_attempts
        answer: VenueOrder | None = None
        for _ in range(self.max_attempts):
            attempts += 1
            try:
                answer = self.venue.submit(intent)
                break
            except VenueTimeoutError as exc:
                with self.conn.transaction():
                    journal.record_event(
                        self.conn,
                        self.session.session_id,
                        "submit_timeout",
                        "warning",
                        at,
                        subject_id=order.order_id,
                        details={"attempt": attempts, "error": str(exc)},
                    )
                try:
                    answer = self.venue.get_order(intent.client_order_id)
                except VenueTimeoutError:
                    answer = None
                if answer is not None:
                    break
            except VenueError as exc:
                with self.conn.transaction():
                    return journal.update_order(
                        self.conn,
                        order,
                        status="rejected",
                        at=at,
                        reject_reason=f"venue: {exc}",
                        submit_attempts=attempts,
                    )
        with self.conn.transaction():
            if answer is None:
                journal.record_event(
                    self.conn,
                    self.session.session_id,
                    "submission_unknown",
                    "critical",
                    at,
                    subject_id=order.order_id,
                    details={"attempts": attempts, "action": "left new; resolved by recover()"},
                )
                return journal.update_order(
                    self.conn, order, status="new", at=at, submit_attempts=attempts
                )
            return self._apply(order, answer, at, submit_attempts=attempts)

    def _apply(
        self,
        order: OrderRow,
        v: VenueOrder,
        at: datetime,
        *,
        submit_attempts: int | None = None,
    ) -> OrderRow:
        """Bring the journal order in line with the venue's view (fills, status)."""
        for vf in v.fills:
            journal.insert_fill(
                self.conn,
                order,
                vf,
                deterministic_id("fill", self.session.session_id, vf.venue_fill_id),
            )
        if order.status == "new" and v.status not in ("new", "rejected", "cancelled", "expired"):
            order = journal.update_order(
                self.conn,
                order,
                status="submitted",
                at=at,
                exchange_order_id=v.exchange_order_id,
                submitted_at=v.accepted_at,
                submit_attempts=submit_attempts,
            )
            submit_attempts = None
        if v.status != order.status or v.filled_quantity != order.filled_quantity:
            order = journal.update_order(
                self.conn,
                order,
                status=v.status,
                at=at,
                filled_quantity=v.filled_quantity,
                avg_fill_price=v.avg_fill_price,
                exchange_order_id=v.exchange_order_id,
                reject_reason=v.reject_reason,
                submitted_at=v.accepted_at if v.status != "rejected" else None,
                submit_attempts=submit_attempts,
            )
        elif submit_attempts is not None:
            order = journal.update_order(
                self.conn, order, status=order.status, at=at, submit_attempts=submit_attempts
            )
        return order

    # ---- recovery / synchronisation ------------------------------------------------------
    def _intent_for(self, order: OrderRow) -> OrderIntent:
        req = journal.get_request(self.conn, order.request_id)
        assert req is not None
        return OrderIntent(
            client_order_id=order.client_order_id,
            instrument_id=self.session.instrument_id,
            side=req["side"],
            quantity=order.quantity,
            order_type="market",
            reduce_only=order.reduce_only,
            purpose=req["purpose"],
            submitted_at=req["created_at"],
            reason=req["reason"],
            stop_distance=req["stop_distance"],
        )

    def recover(self, at: datetime) -> list[OrderRow]:
        """Resolve orders left ``new`` (crash or timeout between journal and venue)."""
        out: list[OrderRow] = []
        for order in journal.session_orders(self.conn, self.session.session_id, open_only=True):
            if order.status != "new":
                continue
            try:
                v = self.venue.get_order(order.client_order_id)
            except VenueTimeoutError:
                continue  # still unknown; retried next cycle
            if v is not None:
                with self.conn.transaction():
                    out.append(self._apply(order, v, at))
                    journal.record_event(
                        self.conn,
                        self.session.session_id,
                        "order_recovered",
                        "warning",
                        at,
                        subject_id=order.order_id,
                        details={"found_at_venue": True, "status": v.status},
                    )
            else:
                with self.conn.transaction():
                    journal.record_event(
                        self.conn,
                        self.session.session_id,
                        "order_recovered",
                        "warning",
                        at,
                        subject_id=order.order_id,
                        details={"found_at_venue": False, "action": "re-submit"},
                    )
                out.append(self.send(order, self._intent_for(order), at))
        return out

    def sync(self, at: datetime) -> None:
        """Pull fills, status changes, venue-created (protective) orders and funding."""
        venue_orders = {v.client_order_id: v for v in self.venue.orders()}
        with self.conn.transaction():
            known = {
                o.client_order_id: o
                for o in journal.session_orders(self.conn, self.session.session_id)
            }
            for cid, o in known.items():
                if not o.is_open or o.status == "new":
                    continue
                v = venue_orders.get(cid)
                if v is None:
                    journal.record_event(
                        self.conn,
                        self.session.session_id,
                        "order_missing_at_venue",
                        "critical",
                        at,
                        subject_id=o.order_id,
                    )
                    continue
                self._apply(o, v, at)
            for cid, v in venue_orders.items():
                if cid in known:
                    continue
                parent = known.get(v.parent_client_order_id or "")
                if parent is None:
                    journal.record_event(
                        self.conn,
                        self.session.session_id,
                        "unknown_venue_order",
                        "critical",
                        at,
                        subject_id=cid,
                        details={"purpose": v.purpose, "status": v.status},
                    )
                    continue
                child, _ = journal.insert_order(
                    self.conn,
                    order_id=order_id_for(cid),
                    client_order_id=cid,
                    request_id=parent.request_id,
                    session_id=self.session.session_id,
                    mode=self.session.mode,
                    purpose=v.purpose,
                    side=v.side,
                    order_type=v.order_type,
                    quantity=v.quantity,
                    reduce_only=v.reduce_only,
                    at=v.accepted_at,
                    status="submitted",
                    parent_order_id=parent.order_id,
                    stop_price=v.stop_price,
                    limit_price=v.limit_price,
                    exchange_order_id=v.exchange_order_id,
                    submitted_at=v.accepted_at,
                )
                known[cid] = self._apply(child, v, at)
            last = journal.last_funding_time(self.conn, self.session.session_id)
            for fu in self.venue.funding():
                if last is None or fu.funding_time > last:
                    journal.insert_funding(self.conn, self.session.session_id, fu)

    def cancel(self, order: OrderRow, at: datetime) -> OrderRow:
        v = self.venue.cancel(order.client_order_id, at)
        with self.conn.transaction():
            if v is None:
                return journal.update_order(
                    self.conn, order, status="cancelled", at=at, reject_reason="unknown at venue"
                )
            return self._apply(order, v, at)


def open_protective(orders: list[OrderRow]) -> list[OrderRow]:
    return [o for o in orders if o.is_open and o.purpose in ("stop_loss", "take_profit")]


def remaining(order: OrderRow) -> Decimal:
    return order.quantity - order.filled_quantity

"""Trade Journal: persistence of sessions, execution requests, orders (state machine), fills,
funding, position snapshots, equity, trade outcomes and the execution event trace.

Functions never commit; the engine / order manager own transaction boundaries. Inserts of
facts reported by a venue (fills, funding, venue-created orders) are idempotent so that a cycle
interrupted at any point can simply be re-run.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from quantlab.common import contract_store
from quantlab.common.log import get_logger, log_event
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import ensure_utc, to_iso_z
from quantlab.contracts import from_payload, to_payload
from quantlab.contracts.generated.common_schema import InstrumentRef
from quantlab.contracts.generated.execution_request_schema import ExecutionRequest
from quantlab.contracts.generated.order_record_schema import OrderRecord
from quantlab.contracts.generated.position_snapshot_schema import PositionSnapshot
from quantlab.contracts.generated.trade_outcome_schema import TradeOutcome
from quantlab.execution.venue import TERMINAL_STATUSES, VenueFill, VenueFunding
from quantlab.sim import decimal_str

PRODUCER = "engine07.execution"
PRODUCER_VERSION = "1.0.0"
SYSTEM_ACTOR = "engine07.execution"
_log = get_logger(__name__)

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "new": frozenset({"new", "submitted", "rejected", "cancelled", "expired"}),
    "submitted": frozenset(
        {"submitted", "partially_filled", "filled", "cancelled", "rejected", "expired"}
    ),
    "partially_filled": frozenset({"partially_filled", "filled", "cancelled", "expired"}),
    "filled": frozenset(),
    "cancelled": frozenset(),
    "rejected": frozenset(),
    "expired": frozenset(),
}


class InvalidTransitionError(RuntimeError):
    pass


def prov(
    sources: list[dict[str, Any]] | None = None,
    at: datetime | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    return provenance(PRODUCER, PRODUCER_VERSION, sources, created_at=at, notes=notes)


def _s(x: Decimal | None) -> str | None:
    return None if x is None else decimal_str(x)


# ---------------------------------------------------------------------------------- sessions
@dataclass(frozen=True)
class Session:
    session_id: str
    strategy_id: str
    strategy_version: str
    mode: str
    kind: str
    instrument_id: str
    timeframe: str
    venue_account_id: str
    initial_capital: Decimal
    latency_ms: int
    params_hash: str
    config: dict[str, Any]
    window_start: datetime | None
    window_end: datetime | None
    status: str
    halt_reason: str | None
    last_bar_close_time: datetime | None

    @property
    def instrument(self) -> InstrumentRef:
        return InstrumentRef.model_validate(self.config["instrument"])


_SESSION_COLS = (
    "session_id, strategy_id, strategy_version, mode, kind, instrument_id, timeframe, "
    "venue_account_id, initial_capital, latency_ms, params_hash, config, window_start, "
    "window_end, status, halt_reason, last_bar_close_time"
)


def _session(row: dict[str, Any]) -> Session:
    return Session(**{k.strip(): row[k.strip()] for k in _SESSION_COLS.split(",")})


def get_session(conn: psycopg.Connection[Any], session_id: str) -> Session | None:
    row = conn.execute(
        f"SELECT {_SESSION_COLS} FROM execution_sessions WHERE session_id=%s", (session_id,)
    ).fetchone()
    return None if row is None else _session(row)


def ensure_session(conn: psycopg.Connection[Any], s: Session, created_by: str) -> Session:
    """Create the session or return the existing one (its configuration must be identical)."""
    conn.execute(
        """INSERT INTO execution_sessions (session_id, strategy_id, strategy_version, mode, kind,
               instrument_id, timeframe, venue_account_id, initial_capital, latency_ms,
               params_hash, config, window_start, window_end, status, created_by)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'active',%s)
           ON CONFLICT (session_id) DO NOTHING""",
        (
            s.session_id,
            s.strategy_id,
            s.strategy_version,
            s.mode,
            s.kind,
            s.instrument_id,
            s.timeframe,
            s.venue_account_id,
            s.initial_capital,
            s.latency_ms,
            s.params_hash,
            Jsonb(s.config),
            s.window_start,
            s.window_end,
            created_by,
        ),
    )
    got = get_session(conn, s.session_id)
    assert got is not None
    if got.config != s.config or got.params_hash != s.params_hash:
        raise ValueError(f"session {s.session_id} exists with a different configuration")
    return got


def list_sessions(conn: psycopg.Connection[Any]) -> list[Session]:
    rows = conn.execute(
        f"SELECT {_SESSION_COLS} FROM execution_sessions ORDER BY created_at"
    ).fetchall()
    return [_session(r) for r in rows]


def set_cursor(conn: psycopg.Connection[Any], session_id: str, bar_close_time: datetime) -> None:
    conn.execute(
        """UPDATE execution_sessions SET last_bar_close_time=%s, updated_at=now()
           WHERE session_id=%s AND (last_bar_close_time IS NULL OR last_bar_close_time < %s)""",
        (bar_close_time, session_id, bar_close_time),
    )


def halt_session(conn: psycopg.Connection[Any], session_id: str, reason: str, at: datetime) -> None:
    row = conn.execute(
        """UPDATE execution_sessions SET status='halted', halt_reason=%s, updated_at=now()
           WHERE session_id=%s AND status <> 'halted' RETURNING session_id""",
        (reason, session_id),
    ).fetchone()
    if row is not None:
        record_event(conn, session_id, "session_halted", "critical", at, details={"reason": reason})
        contract_store.audit(
            conn,
            actor_type="system",
            actor_id=SYSTEM_ACTOR,
            action="execution_session.halt",
            subject_type="execution_session",
            subject_id=session_id,
            details={"reason": reason, "at": to_iso_z(at)},
        )


def complete_session(conn: psycopg.Connection[Any], session_id: str) -> None:
    conn.execute(
        """UPDATE execution_sessions SET status='completed', updated_at=now()
           WHERE session_id=%s AND status='active'""",
        (session_id,),
    )


# ---------------------------------------------------------------------------------- events
def record_event(
    conn: psycopg.Connection[Any],
    session_id: str | None,
    event_type: str,
    severity: str,
    at: datetime,
    *,
    bar_close_time: datetime | None = None,
    subject_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        """INSERT INTO execution_events (session_id, event_type, severity, bar_close_time,
               subject_id, details, occurred_at) VALUES (%s,%s,%s,%s,%s,%s,%s)""",
        (session_id, event_type, severity, bar_close_time, subject_id, Jsonb(details or {}), at),
    )
    level = {"info": logging.DEBUG, "warning": logging.WARNING}.get(severity, logging.ERROR)
    log_event(
        _log,
        event_type,
        level=level,
        session_id=session_id,
        subject_id=subject_id,
        bar_close_time=bar_close_time,
        **(details or {}),
    )


def events(
    conn: psycopg.Connection[Any], session_id: str, event_type: str | None = None
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT event_id, event_type, severity, bar_close_time, subject_id, details, occurred_at
           FROM execution_events WHERE session_id=%s AND (%s::text IS NULL OR event_type=%s)
           ORDER BY event_id""",
        (session_id, event_type, event_type),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------------- requests
def get_request_by_key(
    conn: psycopg.Connection[Any], idempotency_key: str
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM execution_requests WHERE idempotency_key=%s", (idempotency_key,)
    ).fetchone()
    return None if row is None else dict(row)


def get_request(conn: psycopg.Connection[Any], request_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM execution_requests WHERE request_id=%s", (request_id,)
    ).fetchone()
    return None if row is None else dict(row)


def insert_request(
    conn: psycopg.Connection[Any],
    request: ExecutionRequest,
    *,
    session_id: str,
    purpose: str,
    decision: str,
    decision_price: Decimal,
    stop_distance: Decimal | None,
    regime_label: str | None,
    reason: str,
) -> None:
    assert request.risk_assessment_id is not None
    conn.execute(
        """INSERT INTO execution_requests (request_id, session_id, mode, idempotency_key,
               signal_id, strategy_id, strategy_version, permission_id, purpose, side, quantity,
               reduce_only, decision_price, stop_loss_price, stop_distance, regime_label, reason,
               risk_assessment_id, decision, payload, created_at)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            request.request_id,
            session_id,
            request.mode,
            request.idempotency_key,
            request.signal_id,
            request.strategy.strategy_id,
            request.strategy.strategy_version,
            request.permission_id,
            purpose,
            request.side,
            Decimal(request.quantity),
            request.reduce_only,
            decision_price,
            None if request.stop_loss_price is None else Decimal(request.stop_loss_price.root),
            stop_distance,
            regime_label,
            reason,
            request.risk_assessment_id,
            decision,
            Jsonb(to_payload(request)),
            request.created_at,
        ),
    )
    contract_store.publish(conn, request)


# ---------------------------------------------------------------------------------- orders
@dataclass(frozen=True)
class OrderRow:
    order_id: str
    client_order_id: str
    request_id: str
    session_id: str
    mode: str
    parent_order_id: str | None
    purpose: str
    side: str
    order_type: str
    quantity: Decimal
    limit_price: Decimal | None
    stop_price: Decimal | None
    reduce_only: bool
    status: str
    filled_quantity: Decimal
    avg_fill_price: Decimal | None
    exchange_order_id: str | None
    reject_reason: str | None
    submit_attempts: int
    submitted_at: datetime | None
    created_at: datetime
    updated_at: datetime

    @property
    def is_open(self) -> bool:
        return self.status not in TERMINAL_STATUSES


def _order(row: dict[str, Any]) -> OrderRow:
    return OrderRow(**{k: row[k] for k in OrderRow.__dataclass_fields__})


def insert_order(
    conn: psycopg.Connection[Any],
    *,
    order_id: str,
    client_order_id: str,
    request_id: str,
    session_id: str,
    mode: str,
    purpose: str,
    side: str,
    order_type: str,
    quantity: Decimal,
    reduce_only: bool,
    at: datetime,
    status: str = "new",
    parent_order_id: str | None = None,
    stop_price: Decimal | None = None,
    limit_price: Decimal | None = None,
    exchange_order_id: str | None = None,
    submitted_at: datetime | None = None,
) -> tuple[OrderRow, bool]:
    """Insert (idempotent on ``client_order_id``). Returns (order, created)."""
    row = conn.execute(
        """INSERT INTO orders (order_id, client_order_id, request_id, session_id, mode,
               parent_order_id, purpose, side, order_type, quantity, limit_price, stop_price,
               reduce_only, status, exchange_order_id, submitted_at, created_at, updated_at)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (client_order_id) DO NOTHING RETURNING *""",
        (
            order_id,
            client_order_id,
            request_id,
            session_id,
            mode,
            parent_order_id,
            purpose,
            side,
            order_type,
            quantity,
            limit_price,
            stop_price,
            reduce_only,
            status,
            exchange_order_id,
            submitted_at,
            at,
            at,
        ),
    ).fetchone()
    if row is not None:
        record_event(
            conn,
            session_id,
            "order_created",
            "info",
            at,
            subject_id=order_id,
            details={"client_order_id": client_order_id, "status": status, "purpose": purpose},
        )
        return _order(row), True
    existing = get_order_by_cid(conn, client_order_id)
    assert existing is not None
    return existing, False


def get_order_by_cid(conn: psycopg.Connection[Any], client_order_id: str) -> OrderRow | None:
    row = conn.execute(
        "SELECT * FROM orders WHERE client_order_id=%s", (client_order_id,)
    ).fetchone()
    return None if row is None else _order(row)


def get_order(conn: psycopg.Connection[Any], order_id: str) -> OrderRow | None:
    row = conn.execute("SELECT * FROM orders WHERE order_id=%s", (order_id,)).fetchone()
    return None if row is None else _order(row)


def session_orders(
    conn: psycopg.Connection[Any], session_id: str, *, open_only: bool = False
) -> list[OrderRow]:
    rows = conn.execute(
        """SELECT * FROM orders WHERE session_id=%s
             AND (NOT %s OR status IN ('new', 'submitted', 'partially_filled'))
           ORDER BY created_at, order_id""",
        (session_id, open_only),
    ).fetchall()
    return [_order(r) for r in rows]


def update_order(
    conn: psycopg.Connection[Any],
    order: OrderRow,
    *,
    status: str,
    at: datetime,
    filled_quantity: Decimal | None = None,
    avg_fill_price: Decimal | None = None,
    exchange_order_id: str | None = None,
    reject_reason: str | None = None,
    submitted_at: datetime | None = None,
    submit_attempts: int | None = None,
) -> OrderRow:
    """Apply a state-machine transition (also enforced by a DB trigger) and trace it."""
    if status not in ALLOWED_TRANSITIONS[order.status]:
        raise InvalidTransitionError(f"order {order.order_id}: {order.status} -> {status}")
    row = conn.execute(
        """UPDATE orders SET status=%s, filled_quantity=%s, avg_fill_price=%s,
               exchange_order_id=%s, reject_reason=%s, submitted_at=%s, submit_attempts=%s,
               updated_at=%s
           WHERE order_id=%s RETURNING *""",
        (
            status,
            order.filled_quantity if filled_quantity is None else filled_quantity,
            order.avg_fill_price if avg_fill_price is None else avg_fill_price,
            exchange_order_id or order.exchange_order_id,
            reject_reason or order.reject_reason,
            submitted_at or order.submitted_at,
            order.submit_attempts if submit_attempts is None else submit_attempts,
            at,
            order.order_id,
        ),
    ).fetchone()
    assert row is not None
    new = _order(row)
    if new.status != order.status:
        record_event(
            conn,
            order.session_id,
            "order_status",
            "warning" if status == "rejected" else "info",
            at,
            subject_id=order.order_id,
            details={
                "from": order.status,
                "to": status,
                "filled_quantity": _s(new.filled_quantity),
                "reason": reject_reason,
            },
        )
        if status in TERMINAL_STATUSES:
            contract_store.publish(conn, order_record(conn, new))
    return new


def order_record(conn: psycopg.Connection[Any], o: OrderRow) -> OrderRecord:
    sess = get_session(conn, o.session_id)
    assert sess is not None
    fills = conn.execute(
        "SELECT * FROM fills WHERE order_id=%s ORDER BY sequence", (o.order_id,)
    ).fetchall()
    order_type = "market" if o.order_type == "market" else "limit"
    limit = o.limit_price if o.order_type == "limit" else None
    return from_payload(
        OrderRecord,
        {
            "schema_version": "1.0.0",
            "order_id": o.order_id,
            "client_order_id": o.client_order_id,
            "request_id": o.request_id,
            "exchange_order_id": o.exchange_order_id,
            "mode": o.mode,
            "instrument": sess.config["instrument"],
            "side": o.side,
            "order_type": order_type,
            "quantity": _s(o.quantity),
            "limit_price": _s(limit),
            "status": o.status,
            "filled_quantity": _s(o.filled_quantity),
            "avg_fill_price": _s(o.avg_fill_price),
            "fills": [
                {
                    "fill_id": f["fill_id"],
                    "price": _s(f["price"]),
                    "quantity": _s(f["quantity"]),
                    "fee": _s(f["fee"]),
                    "fee_asset": f["fee_asset"],
                    "liquidity": f["liquidity"],
                    "filled_at": to_iso_z(f["filled_at"]),
                }
                for f in fills
            ],
            "reject_reason": o.reject_reason,
            "submitted_at": None if o.submitted_at is None else to_iso_z(o.submitted_at),
            "updated_at": to_iso_z(o.updated_at),
            "provenance": prov(
                notes=f"{o.purpose} order"
                + (f" ({o.order_type} @ {_s(o.stop_price)})" if o.stop_price is not None else ""),
                at=o.updated_at,
            ),
        },
    )


# ---------------------------------------------------------------------------------- fills
def insert_fill(
    conn: psycopg.Connection[Any], order: OrderRow, vf: VenueFill, fill_id: str
) -> bool:
    row = conn.execute(
        """INSERT INTO fills (fill_id, order_id, session_id, mode, venue_fill_id, sequence, side,
               quantity, price, reference_price, fee, fee_asset, liquidity, slippage_cost,
               slippage_bps, filled_at)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (session_id, venue_fill_id) DO NOTHING RETURNING fill_id""",
        (
            fill_id,
            order.order_id,
            order.session_id,
            order.mode,
            vf.venue_fill_id,
            vf.sequence,
            vf.side,
            vf.quantity,
            vf.price,
            vf.reference_price,
            vf.fee,
            vf.fee_asset,
            vf.liquidity,
            vf.slippage_cost,
            vf.slippage_bps,
            vf.filled_at,
        ),
    ).fetchone()
    return row is not None


def session_fills(conn: psycopg.Connection[Any], session_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT f.*, o.purpose, o.request_id, o.client_order_id, o.parent_order_id,
                  r.signal_id, r.reason, r.regime_label
           FROM fills f JOIN orders o USING (order_id)
           JOIN execution_requests r ON r.request_id = o.request_id
           WHERE f.session_id=%s ORDER BY f.sequence""",
        (session_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def insert_funding(conn: psycopg.Connection[Any], session_id: str, fu: VenueFunding) -> bool:
    row = conn.execute(
        """INSERT INTO funding_payments (session_id, funding_time, sequence, rate, position_qty,
               price, amount_quote) VALUES (%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (session_id, funding_time) DO NOTHING RETURNING session_id""",
        (
            session_id,
            fu.funding_time,
            fu.sequence,
            fu.rate,
            fu.position_qty,
            fu.price,
            fu.amount_quote,
        ),
    ).fetchone()
    return row is not None


def last_funding_time(conn: psycopg.Connection[Any], session_id: str) -> datetime | None:
    row = conn.execute(
        "SELECT max(funding_time) AS t FROM funding_payments WHERE session_id=%s", (session_id,)
    ).fetchone()
    return None if row is None else row["t"]


def session_funding(conn: psycopg.Connection[Any], session_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM funding_payments WHERE session_id=%s ORDER BY sequence", (session_id,)
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------------- positions
def insert_position(
    conn: psycopg.Connection[Any],
    session_id: str,
    snap: PositionSnapshot,
    venue_quantity: Decimal | None,
) -> None:
    i = snap.instrument
    conn.execute(
        """INSERT INTO positions (snapshot_id, session_id, mode, instrument_id, quantity,
               venue_quantity, avg_entry_price, mark_price, reconciled, reconciliation_diff,
               as_of, payload)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (snapshot_id) DO NOTHING""",
        (
            snap.snapshot_id,
            session_id,
            snap.mode,
            f"{i.venue}:{i.market_type}:{i.symbol}",
            Decimal(snap.quantity),
            venue_quantity,
            None if snap.avg_entry_price is None else Decimal(snap.avg_entry_price.root),
            None if snap.mark_price is None else Decimal(snap.mark_price.root),
            snap.reconciled,
            snap.reconciliation_diff,
            snap.as_of,
            Jsonb(to_payload(snap)),
        ),
    )


def latest_position(conn: psycopg.Connection[Any], session_id: str) -> PositionSnapshot | None:
    row = conn.execute(
        """SELECT payload FROM positions WHERE session_id=%s
           ORDER BY as_of DESC, recorded_at DESC LIMIT 1""",
        (session_id,),
    ).fetchone()
    return None if row is None else from_payload(PositionSnapshot, row["payload"])


# ---------------------------------------------------------------------------------- equity
def insert_equity(conn: psycopg.Connection[Any], session_id: str, values: dict[str, Any]) -> None:
    conn.execute(
        """INSERT INTO execution_equity (session_id, bar_open_time, bar_close_time, mark_price,
               equity, cash, position, in_market, fees_cum, slippage_cum, funding_cum,
               traded_notional_cum)
           VALUES (%(session_id)s, %(bar_open_time)s, %(bar_close_time)s, %(mark_price)s,
                   %(equity)s, %(cash)s, %(position)s, %(in_market)s, %(fees_cum)s,
                   %(slippage_cum)s, %(funding_cum)s, %(traded_notional_cum)s)
           ON CONFLICT (session_id, bar_close_time) DO NOTHING""",
        {"session_id": session_id, **values},
    )


def session_equity(
    conn: psycopg.Connection[Any],
    session_id: str,
    start: datetime | None = None,
    end: datetime | None = None,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT * FROM execution_equity WHERE session_id=%s
             AND (%s::timestamptz IS NULL OR bar_open_time >= %s)
             AND (%s::timestamptz IS NULL OR bar_close_time <= %s)
           ORDER BY bar_close_time""",
        (session_id, start, start, end, end),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------------- outcomes
def insert_outcome(conn: psycopg.Connection[Any], session_id: str, out: TradeOutcome) -> bool:
    row = conn.execute(
        """INSERT INTO trade_outcomes (outcome_id, session_id, mode, strategy_id, strategy_version,
               direction, entry_time, exit_time, net_pnl_quote, exit_reason, payload)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (outcome_id) DO NOTHING RETURNING outcome_id""",
        (
            out.outcome_id,
            session_id,
            out.mode,
            out.strategy.strategy_id,
            out.strategy.strategy_version,
            out.direction,
            out.entry_time,
            out.exit_time,
            Decimal(str(out.net_pnl_quote)),
            out.exit_reason,
            Jsonb(to_payload(out)),
        ),
    ).fetchone()
    if row is None:
        return False
    contract_store.publish(conn, out)
    return True


def outcome_count(conn: psycopg.Connection[Any], session_id: str) -> int:
    row = conn.execute(
        "SELECT count(*) AS n FROM trade_outcomes WHERE session_id=%s", (session_id,)
    ).fetchone()
    return 0 if row is None else int(row["n"])


def session_outcomes(
    conn: psycopg.Connection[Any],
    session_id: str,
    start: datetime | None = None,
    end: datetime | None = None,
) -> list[TradeOutcome]:
    rows = conn.execute(
        """SELECT payload FROM trade_outcomes WHERE session_id=%s
             AND (%s::timestamptz IS NULL OR exit_time >= %s)
             AND (%s::timestamptz IS NULL OR exit_time <= %s)
           ORDER BY exit_time, outcome_id""",
        (session_id, start, start, end, end),
    ).fetchall()
    return [from_payload(TradeOutcome, r["payload"]) for r in rows]


def ensure_utc_opt(t: datetime | None) -> datetime | None:
    return None if t is None else ensure_utc(t)

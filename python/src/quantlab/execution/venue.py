"""Exchange adapter interface (paper and live venues) and the venue-side value types.

The order manager talks to a venue only through :class:`ExchangeAdapter`. Every order carries a
deterministic ``client_order_id``; venues MUST treat it as an idempotency key (re-submitting an
existing id returns the existing order, never a second one) and MUST answer
:meth:`ExchangeAdapter.get_order` for it - that is what makes retry after a timeout safe.

Quantities are base units, prices quote per base unit, all :class:`~decimal.Decimal`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Literal, Protocol

Mode = Literal["paper", "live"]
Side = Literal["buy", "sell"]
OrderStatus = Literal[
    "new", "submitted", "partially_filled", "filled", "cancelled", "rejected", "expired"
]
Purpose = Literal["entry", "exit", "stop_loss", "take_profit"]
TERMINAL_STATUSES: frozenset[str] = frozenset({"filled", "cancelled", "rejected", "expired"})
OPEN_STATUSES: frozenset[str] = frozenset({"new", "submitted", "partially_filled"})


class VenueError(RuntimeError):
    """The venue refused a request (definitive answer, not a timeout)."""


class VenueTimeoutError(TimeoutError):
    """No answer from the venue in time: the outcome of the request is UNKNOWN."""


@dataclass(frozen=True)
class OrderIntent:
    """What the order manager asks the venue to do (one market order + optional bracket)."""

    client_order_id: str
    instrument_id: str
    side: Side
    quantity: Decimal
    order_type: Literal["market"]
    reduce_only: bool
    purpose: Literal["entry", "exit"]
    submitted_at: datetime
    reason: str = "signal"
    stop_distance: Decimal | None = None  # protective stop attached at fill -/+ distance
    take_profit_distance: Decimal | None = None


@dataclass(frozen=True)
class VenueFill:
    venue_fill_id: str
    client_order_id: str
    sequence: int
    side: Side
    quantity: Decimal
    price: Decimal
    reference_price: Decimal
    fee: Decimal
    fee_asset: str
    liquidity: Literal["maker", "taker"]
    slippage_cost: Decimal
    slippage_bps: float
    filled_at: datetime


@dataclass(frozen=True)
class VenueOrder:
    client_order_id: str
    exchange_order_id: str | None
    instrument_id: str
    side: Side
    order_type: Literal["market", "limit", "stop_market"]
    purpose: Purpose
    quantity: Decimal
    reduce_only: bool
    status: OrderStatus
    filled_quantity: Decimal
    avg_fill_price: Decimal | None
    stop_price: Decimal | None
    limit_price: Decimal | None
    parent_client_order_id: str | None
    reason: str
    reject_reason: str | None
    accepted_at: datetime
    fills: tuple[VenueFill, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class VenueFunding:
    funding_time: datetime
    sequence: int
    rate: Decimal
    position_qty: Decimal
    price: Decimal
    amount_quote: Decimal  # paid (> 0) or received (< 0)


@dataclass(frozen=True)
class VenueAccount:
    """Venue-side account state used for reconciliation."""

    positions: dict[str, Decimal]  # instrument_id -> signed base quantity
    cash_quote: Decimal | None  # None if the venue does not expose it
    open_client_order_ids: frozenset[str]


class ExchangeAdapter(Protocol):
    """Minimal venue interface used by :mod:`quantlab.execution.orders`."""

    @property
    def mode(self) -> Mode: ...

    @property
    def account_id(self) -> str: ...

    def ping(self) -> bool:
        """True if the venue connection is healthy."""
        ...

    def submit(self, intent: OrderIntent) -> VenueOrder:
        """Place an order. Idempotent on ``client_order_id``. Raises :class:`VenueTimeoutError`
        when the outcome is unknown and :class:`VenueError` on a definitive refusal."""
        ...

    def get_order(self, client_order_id: str) -> VenueOrder | None:
        """Current venue state of an order, or None if the venue never accepted it."""
        ...

    def cancel(self, client_order_id: str, at: datetime) -> VenueOrder | None: ...

    def orders(self) -> list[VenueOrder]:
        """All orders of the account (incl. venue-created protective orders)."""
        ...

    def funding(self) -> list[VenueFunding]: ...

    def account(self) -> VenueAccount: ...

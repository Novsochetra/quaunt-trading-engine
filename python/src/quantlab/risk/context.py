"""Explicit, immutable snapshot of everything the pre-trade risk guard may look at.

The guard never reads hidden state: every input is in :class:`RiskContext`. ``None`` means
"unknown" and every check that needs an unknown input fails (fail closed).

Units: equity/PnL in the policy quote asset; ``mark_price`` quote per base unit; quantities in
base units (signed for positions, negative = short); timestamps timezone-aware UTC.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from quantlab.common.timeutils import ensure_utc, parse_utc, to_iso_z
from quantlab.contracts import from_payload, to_payload
from quantlab.contracts.generated.order_record_schema import OrderRecord
from quantlab.contracts.generated.position_snapshot_schema import PositionSnapshot
from quantlab.contracts.generated.strategy_approval_schema import StrategyApproval
from quantlab.contracts.generated.trading_permission_schema import TradingPermission


class ContextValidationError(ValueError):
    """A context document cannot be parsed."""


@dataclass(frozen=True)
class MarketQuote:
    """Reference (mark) price for one instrument and the time it was observed."""

    mark_price: Decimal
    as_of: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "as_of", ensure_utc(self.as_of))


@dataclass(frozen=True)
class RiskContext:
    """Point-in-time inputs of one pre-trade evaluation.

    * ``now``: evaluation time (UTC). The guard never reads the system clock.
    * ``positions``: current position snapshots of the account/mode (net per instrument);
      ``()`` = flat, ``None`` = unknown.
    * ``open_orders``: working orders (status new/submitted/partially_filled count as open);
      ``()`` = none, ``None`` = unknown.
    * ``recent_order_keys``: client order ids / idempotency keys already submitted -> first seen
      time (UTC). ``None`` = unknown -> duplicate check fails.
    * ``market``: instrument key (``venue:market_type:symbol``) -> mark price + observation time.
    * ``kill_switch_engaged``: ``None`` = unknown -> treated as engaged.
    * ``stop_loss_price``: protective stop the caller will place with an exposure-increasing
      order (quote per base). The ``ExecutionRequest`` contract has no such field yet.
    """

    now: datetime
    equity_quote: Decimal | None
    peak_equity_quote: Decimal | None
    day_pnl_quote: Decimal | None
    day_pnl_utc_date: date | None
    positions: tuple[PositionSnapshot, ...] | None = None
    open_orders: tuple[OrderRecord, ...] | None = None
    recent_order_keys: Mapping[str, datetime] | None = None
    market: Mapping[str, MarketQuote] = field(default_factory=dict)
    exchange_connected: bool | None = None
    kill_switch_engaged: bool | None = None
    permission: TradingPermission | None = None
    approval: StrategyApproval | None = None
    stop_loss_price: Decimal | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "now", ensure_utc(self.now))
        if self.positions is not None:
            object.__setattr__(self, "positions", tuple(self.positions))
        if self.open_orders is not None:
            object.__setattr__(self, "open_orders", tuple(self.open_orders))
        if self.recent_order_keys is not None:
            object.__setattr__(
                self,
                "recent_order_keys",
                {k: ensure_utc(v) for k, v in self.recent_order_keys.items()},
            )

    def to_json(self) -> dict[str, Any]:
        def dec(d: Decimal | None) -> str | None:
            return None if d is None else format(d, "f")

        return {
            "now": to_iso_z(self.now),
            "equity_quote": dec(self.equity_quote),
            "peak_equity_quote": dec(self.peak_equity_quote),
            "day_pnl_quote": dec(self.day_pnl_quote),
            "day_pnl_utc_date": None
            if self.day_pnl_utc_date is None
            else self.day_pnl_utc_date.isoformat(),
            "positions": None
            if self.positions is None
            else [to_payload(p) for p in self.positions],
            "open_orders": None
            if self.open_orders is None
            else [to_payload(o) for o in self.open_orders],
            "recent_order_keys": None
            if self.recent_order_keys is None
            else {k: to_iso_z(v) for k, v in sorted(self.recent_order_keys.items())},
            "market": {
                k: {"mark_price": format(q.mark_price, "f"), "as_of": to_iso_z(q.as_of)}
                for k, q in sorted(self.market.items())
            },
            "exchange_connected": self.exchange_connected,
            "kill_switch_engaged": self.kill_switch_engaged,
            "permission": None if self.permission is None else to_payload(self.permission),
            "approval": None if self.approval is None else to_payload(self.approval),
            "stop_loss_price": dec(self.stop_loss_price),
        }

    @classmethod
    def from_json(cls, doc: Mapping[str, Any]) -> RiskContext:
        """Parse a context document (CLI ``--context-file``). Contracts are schema-validated."""

        def dec(name: str) -> Decimal | None:
            raw = doc.get(name)
            if raw is None:
                return None
            if isinstance(raw, bool) or not isinstance(raw, str | int):
                raise ContextValidationError(f"{name}: expected decimal string, got {raw!r}")
            try:
                return Decimal(raw)
            except InvalidOperation:
                raise ContextValidationError(f"{name}: invalid decimal {raw!r}") from None

        def opt_bool(name: str) -> bool | None:
            raw = doc.get(name)
            if raw is not None and not isinstance(raw, bool):
                raise ContextValidationError(f"{name}: expected boolean or null")
            return raw

        try:
            if "now" not in doc:
                raise ContextValidationError("now: required")
            keys = doc.get("recent_order_keys")
            market_raw = doc.get("market") or {}
            day = doc.get("day_pnl_utc_date")
            return cls(
                now=parse_utc(str(doc["now"])),
                equity_quote=dec("equity_quote"),
                peak_equity_quote=dec("peak_equity_quote"),
                day_pnl_quote=dec("day_pnl_quote"),
                day_pnl_utc_date=None if day is None else date.fromisoformat(str(day)),
                positions=None
                if doc.get("positions") is None
                else tuple(from_payload(PositionSnapshot, p) for p in doc["positions"]),
                open_orders=None
                if doc.get("open_orders") is None
                else tuple(from_payload(OrderRecord, o) for o in doc["open_orders"]),
                recent_order_keys=None
                if keys is None
                else {str(k): parse_utc(str(v)) for k, v in keys.items()},
                market={
                    str(k): MarketQuote(
                        mark_price=Decimal(str(v["mark_price"])), as_of=parse_utc(str(v["as_of"]))
                    )
                    for k, v in market_raw.items()
                },
                exchange_connected=opt_bool("exchange_connected"),
                kill_switch_engaged=opt_bool("kill_switch_engaged"),
                permission=None
                if doc.get("permission") is None
                else from_payload(TradingPermission, doc["permission"]),
                approval=None
                if doc.get("approval") is None
                else from_payload(StrategyApproval, doc["approval"]),
                stop_loss_price=dec("stop_loss_price"),
            )
        except ContextValidationError:
            raise
        except (KeyError, TypeError, ValueError, AttributeError, InvalidOperation) as exc:
            raise ContextValidationError(f"invalid context document: {exc}") from exc

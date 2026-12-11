"""Live exchange adapter: a gated Binance USD-M futures skeleton.

**It cannot be exercised in this environment** (``fapi.binance.com`` answers HTTP 451 here and no
keys are configured) and no test ever sends a real order. It exists so that the live path has the
same :class:`~quantlab.execution.venue.ExchangeAdapter` shape as the paper venue and so that the
safety gates are code, not convention.

Construction is refused (:class:`LiveTradingNotAuthorizedError`) unless ALL hold:

1. ``QUANTLAB_LIVE_TRADING_ENABLED=true`` (``Settings.live_trading_enabled``);
2. an authoritative, unrevoked, unexpired **live** ``TradingPermission`` for the exact strategy
   version (a paper permission never qualifies);
3. a ``StrategyApproval`` by a **human** approver to ``controlled_live_eligible``;
4. ``BINANCE_API_KEY`` / ``BINANCE_API_SECRET`` present in the environment (read only via
   :meth:`Settings.secret`; never from files, never logged, redacted in ``repr``).

Keys must be least-privilege: create a dedicated sub-account key with *Enable Futures* only,
**withdrawals disabled**, no universal transfer, and an IP allow-list. The pre-trade risk guard
independently re-checks the flag, permission and approval for every live request, and the
database refuses a live order without a live permission record.

Protective stops are not implemented for live (an intent with a stop/target is refused, fail
closed) - attaching a reduce-only ``STOP_MARKET`` after the entry fill is future work.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

import httpx

from quantlab.common.config import Settings
from quantlab.common.timeutils import ensure_utc
from quantlab.execution.permissions import PermissionGrant, check_grant
from quantlab.execution.venue import (
    Mode,
    OrderIntent,
    OrderStatus,
    VenueAccount,
    VenueError,
    VenueFunding,
    VenueOrder,
    VenueTimeoutError,
)

BINANCE_USDM_BASE_URL = "https://fapi.binance.com"
API_KEY_ENV = "BINANCE_API_KEY"
API_SECRET_ENV = "BINANCE_API_SECRET"

_STATUS: dict[str, OrderStatus] = {
    "NEW": "submitted",
    "PARTIALLY_FILLED": "partially_filled",
    "FILLED": "filled",
    "CANCELED": "cancelled",
    "REJECTED": "rejected",
    "EXPIRED": "expired",
    "EXPIRED_IN_MATCH": "expired",
}


class LiveTradingNotAuthorizedError(PermissionError):
    """Live trading gates are not all satisfied - nothing live may be constructed or sent."""


class _Secret:
    """Holds a credential; its ``repr``/``str`` never reveal the value."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "<redacted>"

    __str__ = __repr__


def live_authorization_failures(
    settings: Settings,
    grant: PermissionGrant | None,
    *,
    strategy_id: str,
    strategy_version: str,
    now: datetime,
) -> list[str]:
    """All reasons live trading is not authorized (empty list = authorized)."""
    reasons: list[str] = []
    if not settings.live_trading_enabled:
        reasons.append("QUANTLAB_LIVE_TRADING_ENABLED is not 'true'")
    check = check_grant(
        grant, strategy_id=strategy_id, strategy_version=strategy_version, mode="live", now=now
    )
    reasons.extend(check.reasons)
    return reasons


def assert_live_authorized(
    settings: Settings,
    grant: PermissionGrant | None,
    *,
    strategy_id: str,
    strategy_version: str,
    now: datetime,
) -> None:
    reasons = live_authorization_failures(
        settings, grant, strategy_id=strategy_id, strategy_version=strategy_version, now=now
    )
    if reasons:
        raise LiveTradingNotAuthorizedError("live trading not authorized: " + "; ".join(reasons))


def sign_query(secret: str, query: str) -> str:
    """Binance ``SIGNED`` endpoint signature: hex HMAC-SHA256 of the query string."""
    return hmac.new(secret.encode(), query.encode(), hashlib.sha256).hexdigest()


def _ms(ts: Any) -> datetime:
    return datetime.fromtimestamp(int(ts) / 1000, tz=UTC)


class BinanceUsdmExchange:
    """Binance USD-M futures adapter skeleton (one symbol, one-way position mode)."""

    def __init__(
        self,
        settings: Settings,
        grant: PermissionGrant | None,
        *,
        strategy_id: str,
        strategy_version: str,
        instrument_id: str,
        now: datetime,
        client: httpx.Client | None = None,
        clock_ms: Callable[[], int] | None = None,
        recv_window_ms: int = 5000,
    ) -> None:
        assert_live_authorized(
            settings,
            grant,
            strategy_id=strategy_id,
            strategy_version=strategy_version,
            now=ensure_utc(now),
        )
        key, secret = settings.secret(API_KEY_ENV), settings.secret(API_SECRET_ENV)
        if not key or not secret:
            raise LiveTradingNotAuthorizedError(
                f"{API_KEY_ENV} / {API_SECRET_ENV} must be set in the environment"
            )
        if not instrument_id.startswith("binance:usdm_perp:"):
            raise ValueError(f"{instrument_id} is not a Binance USD-M instrument")
        self._key = _Secret(key)
        self._secret = _Secret(secret)
        self.instrument_id = instrument_id
        self.symbol = instrument_id.rsplit(":", 1)[1]
        self._client = client or httpx.Client(base_url=BINANCE_USDM_BASE_URL, timeout=10.0)
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self._recv_window_ms = recv_window_ms
        self._account_id = f"binance:usdm:{strategy_id}@{strategy_version}"

    def __repr__(self) -> str:
        return f"BinanceUsdmExchange(account_id={self._account_id!r}, keys=<redacted>)"

    # ---- ExchangeAdapter -------------------------------------------------------------------
    @property
    def mode(self) -> Mode:
        return "live"

    @property
    def account_id(self) -> str:
        return self._account_id

    def ping(self) -> bool:
        try:
            return self._client.get("/fapi/v1/ping").status_code == 200
        except httpx.HTTPError:
            return False

    def submit(self, intent: OrderIntent) -> VenueOrder:
        if intent.instrument_id != self.instrument_id:
            raise VenueError(f"adapter serves {self.instrument_id} only")
        if intent.stop_distance is not None or intent.take_profit_distance is not None:
            raise VenueError("protective brackets are not implemented for live (fail closed)")
        params: dict[str, Any] = {
            "symbol": self.symbol,
            "side": intent.side.upper(),
            "type": "MARKET",
            "quantity": format(intent.quantity, "f"),
            "newClientOrderId": intent.client_order_id,
            "newOrderRespType": "RESULT",
        }
        if intent.reduce_only:
            params["reduceOnly"] = "true"
        try:
            data = self._signed("POST", "/fapi/v1/order", params)
        except VenueError as exc:
            # Duplicate client id => the first attempt was accepted: return that order.
            if "-4116" in str(exc) or "Duplicate" in str(exc):
                existing = self.get_order(intent.client_order_id)
                if existing is not None:
                    return existing
            raise
        return self._order(data, intent.purpose, intent.reason)

    def get_order(self, client_order_id: str) -> VenueOrder | None:
        try:
            data = self._signed(
                "GET",
                "/fapi/v1/order",
                {"symbol": self.symbol, "origClientOrderId": client_order_id},
            )
        except VenueError as exc:
            if "-2013" in str(exc):  # order does not exist
                return None
            raise
        return self._order(data, "entry", "signal")

    def cancel(self, client_order_id: str, at: datetime) -> VenueOrder | None:
        try:
            data = self._signed(
                "DELETE",
                "/fapi/v1/order",
                {"symbol": self.symbol, "origClientOrderId": client_order_id},
            )
        except VenueError as exc:
            if "-2011" in str(exc):  # unknown order
                return None
            raise
        return self._order(data, "entry", "cancel")

    def orders(self) -> list[VenueOrder]:
        rows = self._signed("GET", "/fapi/v1/openOrders", {"symbol": self.symbol})
        return [self._order(r, "entry", "signal") for r in rows]

    def funding(self) -> list[VenueFunding]:
        rows = self._signed(
            "GET", "/fapi/v1/income", {"symbol": self.symbol, "incomeType": "FUNDING_FEE"}
        )
        return [
            VenueFunding(
                funding_time=_ms(r["time"]),
                sequence=int(r["tranId"]),
                rate=Decimal(0),  # not in the income record; join with fundingRate history
                position_qty=Decimal(0),
                price=Decimal(0),
                amount_quote=-Decimal(str(r["income"])),  # income < 0 means paid
            )
            for r in rows
        ]

    def account(self) -> VenueAccount:
        data = self._signed("GET", "/fapi/v2/account", {})
        qty = sum(
            (
                Decimal(str(p["positionAmt"]))
                for p in data.get("positions", [])
                if p.get("symbol") == self.symbol
            ),
            Decimal(0),
        )
        positions = {self.instrument_id: qty}
        open_ids = frozenset(o.client_order_id for o in self.orders())
        return VenueAccount(positions, Decimal(str(data["totalWalletBalance"])), open_ids)

    # ---- transport -------------------------------------------------------------------------
    def _signed(self, method: str, path: str, params: Mapping[str, Any]) -> Any:
        query = urlencode(
            {**params, "recvWindow": self._recv_window_ms, "timestamp": self._clock_ms()}
        )
        query = f"{query}&signature={sign_query(self._secret.reveal(), query)}"
        try:
            resp = self._client.request(
                method, f"{path}?{query}", headers={"X-MBX-APIKEY": self._key.reveal()}
            )
        except httpx.TimeoutException as exc:
            raise VenueTimeoutError(f"{method} {path}: timeout (outcome unknown)") from exc
        except httpx.HTTPError as exc:
            # Connection errors after the request may have been sent: outcome unknown.
            raise VenueTimeoutError(f"{method} {path}: {type(exc).__name__}") from exc
        if resp.status_code >= 500:
            raise VenueTimeoutError(f"{method} {path}: HTTP {resp.status_code} (outcome unknown)")
        if resp.status_code >= 400:
            # Body is Binance's {"code", "msg"} - never echo request headers (API key).
            raise VenueError(f"{method} {path}: HTTP {resp.status_code} {resp.text[:200]}")
        return resp.json()

    def _order(self, d: Mapping[str, Any], purpose: Any, reason: str) -> VenueOrder:
        qty = Decimal(str(d["origQty"]))
        filled = Decimal(str(d.get("executedQty", "0")))
        avg = Decimal(str(d.get("avgPrice", "0")))
        stop = Decimal(str(d.get("stopPrice", "0")))
        typ = str(d.get("type", "MARKET"))
        return VenueOrder(
            client_order_id=str(d["clientOrderId"]),
            exchange_order_id=str(d["orderId"]),
            instrument_id=self.instrument_id,
            side="buy" if d["side"] == "BUY" else "sell",
            order_type="stop_market" if typ == "STOP_MARKET" else "market",
            purpose=purpose,
            quantity=qty,
            reduce_only=bool(d.get("reduceOnly", False)),
            status=_STATUS.get(str(d["status"]), "submitted"),
            filled_quantity=filled,
            avg_fill_price=avg if filled > 0 and avg > 0 else None,
            stop_price=stop if stop > 0 else None,
            limit_price=None,
            parent_client_order_id=None,
            reason=reason,
            reject_reason=None,
            accepted_at=_ms(d.get("updateTime", d.get("time", 0))),
            fills=(),  # per-fill detail comes from /fapi/v1/userTrades (not wired in skeleton)
        )

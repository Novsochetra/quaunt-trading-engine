"""Binance REST adapters (spot via ``data-api.binance.vision``, USD-M futures via ``fapi``).

Both implement :class:`RestMarketAdapter` so collectors are venue-agnostic. Base URLs are
configurable. From the development environment the futures REST host returns HTTP 451
(geo-restricted, ADR 0005); the futures adapter is therefore exercised only with
recorded-shape (synthetic, clearly labelled) payloads in tests.

Responses are returned in the exchange's raw JSON shape; normalisation happens in the collectors
so the raw layer can preserve exactly what was received.
"""

from __future__ import annotations

import os
from typing import Any, Protocol

import httpx

from quantlab.market.adapters.http import HttpClient
from quantlab.market.instruments import SOURCE_SPOT_REST, SOURCE_USDM_REST

SPOT_REST_BASE_URL = "https://data-api.binance.vision"
USDM_REST_BASE_URL = "https://fapi.binance.com"
KLINE_PAGE_LIMIT = 1000


def futures_rest_base_url() -> str | None:
    """Configured USD-M REST base URL (``QUANTLAB_BINANCE_FAPI_BASE_URL``); None = disabled."""
    value = os.environ.get("QUANTLAB_BINANCE_FAPI_BASE_URL", "").strip()
    return value or None


class RestMarketAdapter(Protocol):
    source_id: str
    market_type: str
    http: HttpClient

    def klines(
        self, symbol: str, interval: str, start_ms: int, end_ms: int | None = None, limit: int = ...
    ) -> list[list[Any]]: ...

    def depth(self, symbol: str, limit: int = ...) -> dict[str, Any]: ...

    def server_time_ms(self) -> int: ...


class _BinanceRest:
    source_id: str
    market_type: str
    _prefix: str

    def __init__(
        self,
        base_url: str,
        *,
        transport: httpx.BaseTransport | None = None,
        http: HttpClient | None = None,
        weight_soft_limit: int | None = None,
    ) -> None:
        self.http = http or HttpClient(
            base_url, self.source_id, transport=transport, weight_soft_limit=weight_soft_limit
        )

    def klines(
        self,
        symbol: str,
        interval: str,
        start_ms: int,
        end_ms: int | None = None,
        limit: int = KLINE_PAGE_LIMIT,
    ) -> list[list[Any]]:
        params: dict[str, Any] = {
            "symbol": symbol,
            "interval": interval,
            "startTime": start_ms,
            "limit": limit,
        }
        if end_ms is not None:
            params["endTime"] = end_ms
        data = self.http.get_json(f"{self._prefix}/klines", params)
        if not isinstance(data, list):
            raise ValueError(f"unexpected klines payload: {str(data)[:200]}")
        return data

    def klines_range(
        self, symbol: str, interval: str, start_ms: int, end_ms: int
    ) -> list[list[Any]]:
        """All klines with open time in ``[start_ms, end_ms)``, paging by ``limit``."""
        out: list[list[Any]] = []
        cursor = start_ms
        while cursor < end_ms:
            page = self.klines(symbol, interval, cursor, end_ms - 1)
            if not page:
                break
            out.extend(row for row in page if int(row[0]) < end_ms)
            next_cursor = int(page[-1][0]) + 1
            if next_cursor <= cursor or len(page) < KLINE_PAGE_LIMIT:
                break
            cursor = next_cursor
        return out

    def depth(self, symbol: str, limit: int = 100) -> dict[str, Any]:
        data = self.http.get_json(f"{self._prefix}/depth", {"symbol": symbol, "limit": limit})
        if not isinstance(data, dict) or "lastUpdateId" not in data:
            raise ValueError(f"unexpected depth payload: {str(data)[:200]}")
        return data

    def server_time_ms(self) -> int:
        data = self.http.get_json(f"{self._prefix}/time")
        return int(data["serverTime"])

    def exchange_info(self, symbol: str) -> dict[str, Any]:
        data = self.http.get_json(f"{self._prefix}/exchangeInfo", {"symbol": symbol})
        if not isinstance(data, dict):
            raise ValueError("unexpected exchangeInfo payload")
        return data


class BinanceSpotRest(_BinanceRest):
    source_id = SOURCE_SPOT_REST
    market_type = "spot"
    _prefix = "/api/v3"

    def __init__(
        self,
        base_url: str = SPOT_REST_BASE_URL,
        *,
        transport: httpx.BaseTransport | None = None,
        http: HttpClient | None = None,
    ) -> None:
        # Spot REQUEST_WEIGHT limit is 6000/min (exchangeInfo, 2026-12-11); pause at 80 %.
        super().__init__(base_url, transport=transport, http=http, weight_soft_limit=4800)


class BinanceFuturesRest(_BinanceRest):
    """USD-M perpetual REST. Same interface; plus funding / open-interest endpoints."""

    source_id = SOURCE_USDM_REST
    market_type = "usdm_perp"
    _prefix = "/fapi/v1"

    def __init__(
        self,
        base_url: str = USDM_REST_BASE_URL,
        *,
        transport: httpx.BaseTransport | None = None,
        http: HttpClient | None = None,
    ) -> None:
        # USD-M REQUEST_WEIGHT limit is 2400/min (Binance docs); pause at 80 %.
        super().__init__(base_url, transport=transport, http=http, weight_soft_limit=1920)

    def funding_rate_history(
        self, symbol: str, start_ms: int, end_ms: int, limit: int = 1000
    ) -> list[dict[str, Any]]:
        data = self.http.get_json(
            "/fapi/v1/fundingRate",
            {"symbol": symbol, "startTime": start_ms, "endTime": end_ms, "limit": limit},
        )
        if not isinstance(data, list):
            raise ValueError("unexpected fundingRate payload")
        return data

    def open_interest(self, symbol: str) -> dict[str, Any]:
        data = self.http.get_json("/fapi/v1/openInterest", {"symbol": symbol})
        if not isinstance(data, dict):
            raise ValueError("unexpected openInterest payload")
        return data

    def premium_index(self, symbol: str) -> dict[str, Any]:
        data = self.http.get_json("/fapi/v1/premiumIndex", {"symbol": symbol})
        if not isinstance(data, dict):
            raise ValueError("unexpected premiumIndex payload")
        return data

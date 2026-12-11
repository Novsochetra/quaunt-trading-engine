"""Resilient HTTP client used by every Binance adapter.

* Timeouts on every request; retries with exponential backoff (+ deterministic jitter-free cap)
  for transport errors, HTTP 429/418 and 5xx. ``Retry-After`` is honoured.
* Non-retryable client errors (400, 403, 404, 451, ...) raise :class:`HttpStatusError`
  immediately (404 is returned to callers that ask for it, e.g. unpublished archive files).
* Rate-limit awareness: Binance reports used request weight in ``x-mbx-used-weight-1m``; when
  usage crosses ``weight_soft_limit`` the client sleeps until the next minute window.
* Every failure (retried or final) is appended to :attr:`HttpClient.errors` so ingestion jobs can
  persist them (``market_api_errors``) and the data-quality monitor can report them.
* ``transport`` and ``sleep``/``clock`` are injectable so tests never touch the network.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx

from quantlab.common.log import get_logger, log_event
from quantlab.common.timeutils import Clock, system_clock

log = get_logger(__name__)

RETRYABLE_STATUS = frozenset({418, 429, 500, 502, 503, 504})
USER_AGENT = "quantlab-market/1.0"


@dataclass(frozen=True)
class ApiError:
    occurred_at: datetime
    source_id: str
    method: str
    url: str
    status_code: int | None
    error: str
    retried: bool


class HttpStatusError(RuntimeError):
    def __init__(self, status_code: int, url: str, body: str) -> None:
        self.status_code = status_code
        self.url = url
        self.body = body[:500]
        super().__init__(f"HTTP {status_code} for {url}: {self.body}")


class HttpRetryExhaustedError(RuntimeError):
    pass


@dataclass
class HttpClient:
    base_url: str
    source_id: str
    transport: httpx.BaseTransport | None = None
    timeout_s: float = 20.0
    max_retries: int = 4
    backoff_base_s: float = 0.5
    backoff_max_s: float = 30.0
    weight_soft_limit: int | None = None
    sleep: Callable[[float], None] = time.sleep
    clock: Clock = system_clock
    errors: list[ApiError] = field(default_factory=list)
    _client: httpx.Client | None = field(default=None, init=False, repr=False)

    def _http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(
                base_url=self.base_url,
                transport=self.transport,
                timeout=httpx.Timeout(self.timeout_s),
                headers={"User-Agent": USER_AGENT},
                follow_redirects=True,
            )
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def _record(self, url: str, status: int | None, error: str, retried: bool) -> None:
        self.errors.append(
            ApiError(self.clock(), self.source_id, "GET", url, status, error[:500], retried)
        )
        log_event(log, "http_error", source=self.source_id, url=url, status=status, retried=retried)

    def _backoff(self, attempt: int, retry_after: str | None) -> float:
        if retry_after is not None:
            try:
                return min(float(retry_after), self.backoff_max_s * 4)
            except ValueError:
                pass
        return float(min(self.backoff_base_s * (2**attempt), self.backoff_max_s))

    def _respect_weight(self, response: httpx.Response) -> None:
        if self.weight_soft_limit is None:
            return
        used = response.headers.get("x-mbx-used-weight-1m")
        if used is not None and used.isdigit() and int(used) >= self.weight_soft_limit:
            now = self.clock()
            wait = 60.0 - (now.second + now.microsecond / 1e6) + 0.5
            log_event(log, "rate_limit_pause", source=self.source_id, used=used, wait_s=wait)
            self.sleep(wait)

    def get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        allow_404: bool = False,
    ) -> httpx.Response | None:
        """GET with retries. Returns ``None`` for 404 when ``allow_404``."""
        url = str(self._http().build_request("GET", path, params=params).url)
        for attempt in range(self.max_retries + 1):
            last = attempt == self.max_retries
            try:
                response = self._http().get(path, params=params)
            except httpx.TransportError as exc:
                self._record(url, None, f"{type(exc).__name__}: {exc}", retried=not last)
                if last:
                    raise HttpRetryExhaustedError(f"transport failure for {url}: {exc}") from exc
                self.sleep(self._backoff(attempt, None))
                continue
            status = response.status_code
            if status == 200:
                self._respect_weight(response)
                return response
            if status == 404 and allow_404:
                return None
            if status in RETRYABLE_STATUS:
                self._record(url, status, response.text, retried=not last)
                if last:
                    raise HttpRetryExhaustedError(f"HTTP {status} for {url} after retries")
                self.sleep(self._backoff(attempt, response.headers.get("retry-after")))
                continue
            self._record(url, status, response.text, retried=False)
            raise HttpStatusError(status, url, response.text)
        raise AssertionError("unreachable")  # pragma: no cover

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        response = self.get(path, params)
        assert response is not None
        return response.json()

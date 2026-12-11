"""HTTP fetching for news sources (httpx). Injected into the services so tests never hit the
network: a fetcher is any callable ``url -> FetchResult``."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import httpx

USER_AGENT = "quantlab-news-collector/0.1 (research; public feeds)"
MAX_BYTES = 8 * 1024 * 1024
TIMEOUT_S = 20.0


@dataclass(frozen=True)
class FetchResult:
    url: str
    status_code: int  # 0 = transport error
    content: bytes
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status_code == 200 and self.error is None


Fetcher = Callable[[str], FetchResult]


def http_fetcher(timeout: float = TIMEOUT_S) -> Fetcher:
    """Build a fetcher honouring the environment proxy / CA settings (``trust_env``)."""
    client = httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, text/html;q=0.8",
        },
    )

    def fetch(url: str) -> FetchResult:
        try:
            with client.stream("GET", url) as resp:
                chunks: list[bytes] = []
                size = 0
                for chunk in resp.iter_bytes():
                    size += len(chunk)
                    if size > MAX_BYTES:
                        return FetchResult(
                            url, resp.status_code, b"", f"response exceeds {MAX_BYTES} bytes"
                        )
                    chunks.append(chunk)
                return FetchResult(url, resp.status_code, b"".join(chunks))
        except httpx.HTTPError as exc:
            return FetchResult(url, 0, b"", f"{type(exc).__name__}: {exc}")

    return fetch

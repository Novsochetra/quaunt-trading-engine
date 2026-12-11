"""Shared helpers for Engine 01 tests: recorded fixtures, mock transports, fixed clocks."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import polars as pl
import pytest

from quantlab.common.datasets import DatasetStore
from quantlab.market.adapters.archive import BinanceArchiveClient
from quantlab.market.adapters.http import HttpClient
from quantlab.market.adapters.rest import BinanceSpotRest
from quantlab.market.candles import CANDLE_SCHEMA
from quantlab.market.collector import MarketContext
from quantlab.market.instruments import SOURCE_ARCHIVE

FIXTURES = Path(__file__).parent / "fixtures"
ARCHIVE = FIXTURES / "archive"
REST = FIXTURES / "rest"
WS = FIXTURES / "ws"


def fixed_clock(dt: datetime) -> Callable[[], datetime]:
    return lambda: dt


def no_sleep(_: float) -> None:
    return None


class ArchiveServer:
    """Serves files below ``tests/market/fixtures/archive`` like data.binance.vision.

    ``overrides`` maps an archive path (``data/...``) to bytes (e.g. a tampered zip);
    unknown paths return 404. ``requests`` records every requested path.
    """

    def __init__(self, overrides: dict[str, bytes] | None = None) -> None:
        self.overrides = overrides or {}
        self.requests: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.lstrip("/")
        self.requests.append(path)
        if path in self.overrides:
            return httpx.Response(200, content=self.overrides[path])
        rel = path.removeprefix("data/")
        f = ARCHIVE / rel
        if f.is_file():
            return httpx.Response(200, content=f.read_bytes())
        return httpx.Response(404, text="<Error><Code>NoSuchKey</Code></Error>")

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


def archive_client(data_dir: Path, server: ArchiveServer, workers: int = 1) -> BinanceArchiveClient:
    http = HttpClient(
        "https://data.binance.vision",
        SOURCE_ARCHIVE,
        transport=server.transport(),
        sleep=no_sleep,
    )
    return BinanceArchiveClient(data_dir, http=http, max_workers=workers)


class SpotRestServer:
    """Serves the recorded spot REST responses (klines, depth, time)."""

    def __init__(self, klines: list[list[Any]] | None = None) -> None:
        self.klines = (
            klines if klines is not None else load_json(REST / "spot_klines_1h_limit5.json")
        )
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        p = request.url.path
        if p.endswith("/time"):
            return httpx.Response(200, json=load_json(REST / "spot_time.json"))
        if p.endswith("/klines"):
            start = int(request.url.params.get("startTime", 0))
            end = int(request.url.params.get("endTime", 2**62))
            rows = [r for r in self.klines if start <= int(r[0]) <= end]
            return httpx.Response(200, json=rows)
        if p.endswith("/depth"):
            return httpx.Response(200, json=load_json(REST / "spot_depth_limit20.json"))
        return httpx.Response(404)

    def adapter(self) -> BinanceSpotRest:
        http = HttpClient(
            "https://data-api.binance.vision",
            "binance_spot_rest",
            transport=httpx.MockTransport(self.handler),
            sleep=no_sleep,
        )
        return BinanceSpotRest(http=http)


def load_json(path: Path) -> Any:
    return json.loads(path.read_text())


def make_ctx(
    db: Any,
    tmp_path: Path,
    now: datetime,
    *,
    archive: ArchiveServer | None = None,
    spot: SpotRestServer | None = None,
) -> MarketContext:
    server = archive or ArchiveServer()
    return MarketContext(
        conn=db,
        store=DatasetStore(tmp_path),
        archive=archive_client(tmp_path, server),
        spot_rest=spot.adapter() if spot else None,
        futures_rest=None,
        clock=fixed_clock(now),
    )


def synthetic_candles(
    n: int, *, start: datetime = datetime(2024, 1, 1, tzinfo=UTC), seed: int = 7, step_h: int = 1
) -> pl.DataFrame:
    """SYNTHETIC random-walk candles (clearly not market data) in the canonical schema."""
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    open_ = np.concatenate(([100.0], close[:-1]))
    high = np.maximum(open_, close) * (1 + rng.uniform(0, 0.005, n))
    low = np.minimum(open_, close) * (1 - rng.uniform(0, 0.005, n))
    vol = rng.uniform(1, 10, n)
    times = pl.datetime_range(
        start, start + timedelta(hours=step_h * (n - 1)), f"{step_h}h", eager=True, time_zone="UTC"
    ).cast(pl.Datetime("us", "UTC"))
    return pl.DataFrame(
        {
            "open_time": times,
            "close_time": times + timedelta(hours=step_h),
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": vol,
            "quote_volume": vol * close,
            "trade_count": rng.integers(1, 100, n),
            "taker_buy_base": vol * rng.uniform(0, 1, n),
            "taker_buy_quote": vol * close * 0.5,
            "source": ["synthetic"] * n,
            "source_uri": ["synthetic://test"] * n,
            "ingested_at": [start] * n,
        }
    ).cast(CANDLE_SCHEMA)


@pytest.fixture
def spot_day_1h() -> bytes:
    return (ARCHIVE / "spot/daily/klines/BTCUSDT/1h/BTCUSDT-1h-2026-12-09.zip").read_bytes()

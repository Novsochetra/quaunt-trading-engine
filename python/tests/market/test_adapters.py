"""Exchange adapters: archive checksum/cache, HTTP retry/backoff/rate limits, REST shapes."""

from __future__ import annotations

import os
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from quantlab.market.adapters.archive import (
    ArchiveFile,
    BinanceArchiveClient,
    ChecksumMismatchError,
    parse_checksum_file,
)
from quantlab.market.adapters.http import HttpClient, HttpRetryExhaustedError, HttpStatusError
from quantlab.market.adapters.rest import BinanceFuturesRest, BinanceSpotRest
from quantlab.market.orderbook import DepthSnapshot

from .conftest import REST, ArchiveServer, SpotRestServer, archive_client, load_json, no_sleep

SPOT_DAY = ArchiveFile("spot", "klines", "daily", "BTCUSDT", date(2026, 12, 9), "1h")


def test_archive_paths_match_real_layout() -> None:
    assert SPOT_DAY.path == "data/spot/daily/klines/BTCUSDT/1h/BTCUSDT-1h-2026-12-09.zip"
    m = ArchiveFile("spot", "klines", "monthly", "BTCUSDT", date(2023, 1, 1), "4h")
    assert m.path == "data/spot/monthly/klines/BTCUSDT/4h/BTCUSDT-4h-2023-01.zip"
    f = ArchiveFile("usdm_perp", "fundingRate", "monthly", "BTCUSDT", date(2023, 1, 1))
    assert f.path == "data/futures/um/monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-2023-01.zip"
    o = ArchiveFile("usdm_perp", "metrics", "daily", "BTCUSDT", date(2026, 12, 9))
    assert o.path == "data/futures/um/daily/metrics/BTCUSDT/BTCUSDT-metrics-2026-12-09.zip"
    p = ArchiveFile("usdm_perp", "premiumIndexKlines", "daily", "BTCUSDT", date(2026, 12, 9), "1h")
    assert p.path.endswith("premiumIndexKlines/BTCUSDT/1h/BTCUSDT-1h-2026-12-09.zip")
    with pytest.raises(ValueError):
        ArchiveFile("spot", "fundingRate", "monthly", "BTCUSDT", date(2023, 1, 1))
    with pytest.raises(ValueError):
        ArchiveFile("spot", "klines", "daily", "BTCUSDT", date(2023, 1, 1))  # no interval


def test_fetch_verifies_checksum_and_caches(tmp_path: Path) -> None:
    server = ArchiveServer()
    client = archive_client(tmp_path, server)
    first = client.fetch(SPOT_DAY)
    assert first.ok and not first.from_cache and first.local_path is not None
    assert first.sha256 == "935f2087cb58e3753f36aa89d239e1b015bcf15ade86d6a7ea157ca1fb0bdae2"
    assert not os.access(first.local_path, os.W_OK) or os.geteuid() == 0  # read-only file
    assert oct(first.local_path.stat().st_mode & 0o777) == "0o444"
    n = len(server.requests)
    second = client.fetch(SPOT_DAY)
    assert second.ok and second.from_cache and len(server.requests) == n  # no network
    assert client.read_csv_bytes(second).startswith(b"1796774400000000,")


def test_checksum_mismatch_is_rejected_not_cached(tmp_path: Path, spot_day_1h: bytes) -> None:
    tampered = spot_day_1h[:-10] + b"0123456789"
    server = ArchiveServer({SPOT_DAY.path: tampered})
    client = archive_client(tmp_path, server)
    res = client.fetch(SPOT_DAY)
    assert res.status == "checksum_mismatch" and "sha256" in (res.error or "")
    assert not client.local_path(SPOT_DAY).exists()
    assert server.requests.count(SPOT_DAY.path) == 2  # one retry


def test_corrupted_cache_is_detected_and_refetched(tmp_path: Path) -> None:
    server = ArchiveServer()
    client = archive_client(tmp_path, server)
    p = client.fetch(SPOT_DAY).local_path
    assert p is not None
    p.chmod(0o644)
    p.write_bytes(b"garbage")
    res = client.fetch(SPOT_DAY)
    assert res.ok and not res.from_cache


def test_unpublished_file_is_not_found(tmp_path: Path) -> None:
    client = archive_client(tmp_path, ArchiveServer())
    res = client.fetch(ArchiveFile("spot", "klines", "daily", "BTCUSDT", date(2030, 1, 1), "1h"))
    assert res.status == "not_found" and not res.ok
    assert client.http.errors == []  # 404 of an unpublished file is not an API error


def test_parse_checksum_file_validates_name() -> None:
    line = "935f2087cb58e3753f36aa89d239e1b015bcf15ade86d6a7ea157ca1fb0bdae2  BTCUSDT-1h-2026-12-09.zip"
    assert parse_checksum_file(line, "BTCUSDT-1h-2026-12-09.zip").startswith("935f")
    with pytest.raises(ChecksumMismatchError):
        parse_checksum_file(line, "BTCUSDT-4h-2026-12-09.zip")
    with pytest.raises(ChecksumMismatchError):
        parse_checksum_file("<html>oops</html>", "x.zip")


def test_fetch_many_concurrent_keeps_order(tmp_path: Path) -> None:
    client = archive_client(tmp_path, ArchiveServer(), workers=4)
    specs = [SPOT_DAY, ArchiveFile("spot", "klines", "daily", "BTCUSDT", date(2023, 1, 1), "1h")]
    out = client.fetch_many(specs)
    assert [r.spec for r in out] == specs and all(r.ok for r in out)


# -- HttpClient -----------------------------------------------------------------------------
class Scripted:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = responses
        self.calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        r = self.responses[min(self.calls, len(self.responses) - 1)]
        self.calls += 1
        if isinstance(r, Exception):
            raise r
        assert isinstance(r, httpx.Response)
        return r


def client_for(script: Scripted, sleeps: list[float], **kw: Any) -> HttpClient:
    return HttpClient(
        "https://example.test",
        "binance_spot_rest",
        transport=httpx.MockTransport(script),
        sleep=sleeps.append,
        **kw,
    )


def test_retries_5xx_with_exponential_backoff() -> None:
    sleeps: list[float] = []
    script = Scripted(
        [httpx.Response(502), httpx.Response(503), httpx.Response(200, json={"ok": 1})]
    )
    c = client_for(script, sleeps)
    assert c.get_json("/x") == {"ok": 1}
    assert sleeps == [0.5, 1.0]
    assert [e.status_code for e in c.errors] == [502, 503] and all(e.retried for e in c.errors)


def test_429_honours_retry_after() -> None:
    sleeps: list[float] = []
    script = Scripted(
        [httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200, json=[])]
    )
    assert client_for(script, sleeps).get_json("/x") == []
    assert sleeps == [7.0]


def test_451_is_not_retried_and_is_recorded() -> None:
    sleeps: list[float] = []
    script = Scripted([httpx.Response(451, text="Service unavailable from a restricted location")])
    c = client_for(script, sleeps)
    with pytest.raises(HttpStatusError) as exc:
        c.get("/fapi/v1/time")
    assert exc.value.status_code == 451 and script.calls == 1 and sleeps == []
    assert c.errors[0].status_code == 451 and not c.errors[0].retried


def test_transport_errors_exhaust_retries() -> None:
    sleeps: list[float] = []
    script = Scripted([httpx.ConnectTimeout("timeout")])
    c = client_for(script, sleeps, max_retries=2)
    with pytest.raises(HttpRetryExhaustedError):
        c.get("/x")
    assert script.calls == 3 and len(c.errors) == 3 and not c.errors[-1].retried


def test_rate_limit_weight_pauses_until_next_minute() -> None:
    sleeps: list[float] = []
    script = Scripted([httpx.Response(200, json={}, headers={"x-mbx-used-weight-1m": "5000"})])
    c = client_for(
        script,
        sleeps,
        weight_soft_limit=4800,
        clock=lambda: datetime(2026, 1, 1, 0, 0, 45, tzinfo=UTC),
    )
    c.get_json("/x")
    assert sleeps == [15.5]


# -- REST adapters ----------------------------------------------------------------------------
def test_spot_rest_recorded_shapes() -> None:
    server = SpotRestServer()
    rest = server.adapter()
    rows = rest.klines("BTCUSDT", "1h", 0)
    assert len(rows) == 5 and len(rows[0]) == 12 and isinstance(rows[0][1], str)
    assert rest.server_time_ms() == load_json(REST / "spot_time.json")["serverTime"]
    snap = DepthSnapshot.from_rest(rest.depth("BTCUSDT", 20), datetime(2026, 12, 11, tzinfo=UTC))
    assert len(snap.bids) == 20 and snap.bids[0][0] < snap.asks[0][0]
    assert snap.exchange_time is None  # spot REST depth carries no timestamp


def test_klines_range_pages_until_end() -> None:
    hour = 3_600_000
    t0 = 1_704_067_200_000
    synthetic = [
        [t0 + i * hour, "1", "1", "1", "1", "0", t0 + (i + 1) * hour - 1, "0", 0, "0", "0", "0"]
        for i in range(2500)
    ]

    def handler(req: httpx.Request) -> httpx.Response:
        start = int(req.url.params["startTime"])
        end = int(req.url.params["endTime"])
        limit = int(req.url.params["limit"])
        rows = [r for r in synthetic if start <= int(r[0]) <= end][:limit]  # type: ignore[call-overload]
        return httpx.Response(200, json=rows)

    http = HttpClient(
        "https://x", "binance_spot_rest", transport=httpx.MockTransport(handler), sleep=no_sleep
    )
    rest = BinanceSpotRest(http=http)
    out = rest.klines_range("BTCUSDT", "1h", t0, t0 + 2400 * hour)
    assert len(out) == 2400 and out[-1][0] == t0 + 2399 * hour


def test_futures_rest_same_interface_with_synthetic_recorded_shape() -> None:
    """USD-M REST is geo-blocked here (HTTP 451). Payloads below are SYNTHETIC, shaped exactly
    like the documented fapi responses (fields/types), to test the adapter plumbing only."""
    payloads: dict[str, Any] = {
        "/fapi/v1/time": {"serverTime": 1796983190282},
        "/fapi/v1/depth": {
            "lastUpdateId": 123,
            "E": 1796983190282,
            "T": 1796983190280,
            "bids": [["100.10", "1.000"]],
            "asks": [["100.20", "2.000"]],
        },
        "/fapi/v1/fundingRate": [
            {
                "symbol": "BTCUSDT",
                "fundingRate": "0.00010000",
                "fundingTime": 1796976000000,
                "markPrice": "100.0",
            }
        ],
        "/fapi/v1/openInterest": {
            "symbol": "BTCUSDT",
            "openInterest": "10.5",
            "time": 1796983190282,
        },
        "/fapi/v1/klines": [
            [1796976000000, "1", "2", "0.5", "1.5", "10", 1796979599999, "15", 3, "5", "7", "0"]
        ],
    }

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payloads[req.url.path])

    http = HttpClient(
        "https://fapi.example",
        "binance_usdm_rest",
        transport=httpx.MockTransport(handler),
        sleep=no_sleep,
    )
    fut = BinanceFuturesRest(http=http)
    assert fut.server_time_ms() == 1796983190282
    snap = DepthSnapshot.from_rest(fut.depth("BTCUSDT", 5), datetime(2026, 12, 11, tzinfo=UTC))
    assert snap.exchange_time is not None and snap.last_update_id == 123
    assert fut.funding_rate_history("BTCUSDT", 0, 1)[0]["fundingRate"] == "0.00010000"
    assert fut.open_interest("BTCUSDT")["openInterest"] == "10.5"
    assert len(fut.klines("BTCUSDT", "1h", 0)) == 1


@pytest.mark.network
@pytest.mark.skipif(os.environ.get("QUANTLAB_NETWORK_TESTS") != "1", reason="network opt-in")
def test_network_real_archive_and_spot_rest(tmp_path: Path) -> None:
    client = BinanceArchiveClient(tmp_path)
    res = client.fetch(SPOT_DAY)
    assert (
        res.ok and res.sha256 == "935f2087cb58e3753f36aa89d239e1b015bcf15ade86d6a7ea157ca1fb0bdae2"
    )
    rows = BinanceSpotRest().klines("BTCUSDT", "1h", 1796774400000, limit=2)
    assert int(rows[0][0]) == 1796774400000

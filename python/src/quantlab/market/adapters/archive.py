"""Client for the Binance public bulk archive (``https://data.binance.vision``).

Layout (probed 2026-12-11, see ``docs/engines/engine01_market_intelligence.md``)::

    data/{spot|futures/um}/{daily|monthly}/{data_type}/{SYMBOL}/[{interval}/]{FILE}.zip
    FILE = {SYMBOL}-{interval}-{date}            for klines / markPriceKlines / indexPriceKlines /
                                                 premiumIndexKlines
         = {SYMBOL}-{data_type}-{date}           for aggTrades / trades / fundingRate / metrics /
                                                 bookDepth
    date = YYYY-MM-DD (daily) | YYYY-MM (monthly)

Every zip has a sibling ``.zip.CHECKSUM`` file (``<sha256>  <file name>``). Each download is
verified against it; verified zips are cached read-only under
``<data_dir>/raw_archives/data.binance.vision/<path>`` (the raw layer) and reused offline.
Unpublished files (HTTP 404) are reported as ``not_found``, never treated as empty data.
"""

from __future__ import annotations

import io
import os
import tempfile
import zipfile
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal

import httpx

from quantlab.common.hashing import sha256_bytes, sha256_file
from quantlab.common.log import get_logger, log_event
from quantlab.market.adapters.http import HttpClient, HttpRetryExhaustedError, HttpStatusError
from quantlab.market.instruments import SOURCE_ARCHIVE

log = get_logger(__name__)

ARCHIVE_BASE_URL = "https://data.binance.vision"
CACHE_SUBDIR = "raw_archives/data.binance.vision"

Period = Literal["daily", "monthly"]
FetchStatus = Literal["ok", "not_found", "checksum_mismatch", "error"]

KLINE_LIKE = frozenset({"klines", "markPriceKlines", "indexPriceKlines", "premiumIndexKlines"})
SPOT_TYPES = frozenset({"klines", "aggTrades", "trades"})
FUTURES_TYPES = frozenset(
    {
        "klines",
        "aggTrades",
        "trades",
        "fundingRate",
        "metrics",
        "markPriceKlines",
        "indexPriceKlines",
        "premiumIndexKlines",
        "bookDepth",
    }
)


class ChecksumMismatchError(RuntimeError):
    pass


@dataclass(frozen=True)
class ArchiveFile:
    """Identifies one archive zip."""

    market_type: str  # 'spot' | 'usdm_perp'
    data_type: str
    period: Period
    symbol: str
    day: date  # first day of the month for monthly files
    interval: str | None = None

    def __post_init__(self) -> None:
        allowed = SPOT_TYPES if self.market_type == "spot" else FUTURES_TYPES
        if self.market_type not in ("spot", "usdm_perp") or self.data_type not in allowed:
            raise ValueError(f"{self.data_type} not available for {self.market_type}")
        if (self.data_type in KLINE_LIKE) != (self.interval is not None):
            raise ValueError(f"interval required exactly for kline-like types: {self}")

    @property
    def date_label(self) -> str:
        return self.day.strftime("%Y-%m") if self.period == "monthly" else self.day.isoformat()

    @property
    def file_name(self) -> str:
        middle = self.interval if self.data_type in KLINE_LIKE else self.data_type
        return f"{self.symbol}-{middle}-{self.date_label}.zip"

    @property
    def path(self) -> str:
        market = "spot" if self.market_type == "spot" else "futures/um"
        parts = ["data", market, self.period, self.data_type, self.symbol]
        if self.interval is not None:
            parts.append(self.interval)
        parts.append(self.file_name)
        return "/".join(parts)


@dataclass(frozen=True)
class FetchedArchive:
    spec: ArchiveFile
    status: FetchStatus
    url: str
    local_path: Path | None = None
    sha256: str | None = None
    from_cache: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def parse_checksum_file(text: str, expected_name: str) -> str:
    """Parse ``<sha256>  <name>``; the name must match the zip it describes."""
    parts = text.strip().split()
    if len(parts) != 2 or len(parts[0]) != 64:
        raise ChecksumMismatchError(f"unparseable CHECKSUM content: {text[:120]!r}")
    digest, name = parts[0].lower(), parts[1]
    if name != expected_name:
        raise ChecksumMismatchError(f"CHECKSUM names {name!r}, expected {expected_name!r}")
    if any(c not in "0123456789abcdef" for c in digest):
        raise ChecksumMismatchError(f"invalid digest {digest!r}")
    return digest


def read_zip_csv(path: Path) -> bytes:
    """Return the bytes of the single CSV member of an archive zip."""
    with zipfile.ZipFile(path) as zf:
        members = [m for m in zf.namelist() if m.lower().endswith(".csv")]
        if len(members) != 1:
            raise ValueError(f"{path.name}: expected exactly one CSV member, got {members}")
        return zf.read(members[0])


class BinanceArchiveClient:
    """Downloads, verifies and caches archive zips."""

    def __init__(
        self,
        data_dir: Path,
        *,
        base_url: str = ARCHIVE_BASE_URL,
        transport: httpx.BaseTransport | None = None,
        http: HttpClient | None = None,
        max_workers: int = 8,
    ) -> None:
        self.cache_dir = data_dir / CACHE_SUBDIR
        self.http = http or HttpClient(base_url, SOURCE_ARCHIVE, transport=transport)
        self.base_url = base_url.rstrip("/")
        self.max_workers = max_workers

    def local_path(self, spec: ArchiveFile) -> Path:
        return self.cache_dir / spec.path

    def url(self, spec: ArchiveFile) -> str:
        return f"{self.base_url}/{spec.path}"

    def _cached(self, spec: ArchiveFile) -> FetchedArchive | None:
        zip_path = self.local_path(spec)
        sum_path = zip_path.with_name(zip_path.name + ".CHECKSUM")
        if not (zip_path.exists() and sum_path.exists()):
            return None
        expected = parse_checksum_file(sum_path.read_text(), spec.file_name)
        if sha256_file(zip_path) != expected:
            log_event(log, "archive_cache_corrupt", path=str(zip_path))
            zip_path.chmod(0o644)
            zip_path.unlink()
            return None
        return FetchedArchive(spec, "ok", self.url(spec), zip_path, expected, from_cache=True)

    def fetch(self, spec: ArchiveFile, *, refresh: bool = False) -> FetchedArchive:
        """Return a verified local copy of ``spec`` (downloading it if needed)."""
        url = self.url(spec)
        if not refresh:
            cached = self._cached(spec)
            if cached is not None:
                return cached
        try:
            checksum_resp = self.http.get(f"/{spec.path}.CHECKSUM", allow_404=True)
            if checksum_resp is None:
                return FetchedArchive(spec, "not_found", url)
            expected = parse_checksum_file(checksum_resp.text, spec.file_name)
            for attempt in range(2):
                zip_resp = self.http.get(f"/{spec.path}", allow_404=True)
                if zip_resp is None:
                    return FetchedArchive(spec, "not_found", url, error="zip missing")
                content = zip_resp.content
                actual = sha256_bytes(content)
                if actual == expected:
                    break
                log_event(log, "archive_checksum_mismatch", url=url, attempt=attempt)
            else:
                return FetchedArchive(
                    spec,
                    "checksum_mismatch",
                    url,
                    error=f"sha256 {actual} != published {expected}",
                )
        except (HttpStatusError, HttpRetryExhaustedError, ChecksumMismatchError) as exc:
            return FetchedArchive(spec, "error", url, error=str(exc))
        zip_path = self.local_path(spec)
        self._write_atomic(zip_path, content)
        self._write_atomic(zip_path.with_name(zip_path.name + ".CHECKSUM"), checksum_resp.content)
        return FetchedArchive(spec, "ok", url, zip_path, expected)

    @staticmethod
    def _write_atomic(path: Path, content: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".part")
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        if path.exists():
            path.chmod(0o644)
        os.replace(tmp, path)
        path.chmod(0o444)

    def fetch_many(
        self, specs: Iterable[ArchiveFile], *, refresh: bool = False
    ) -> list[FetchedArchive]:
        """Fetch several files concurrently (bounded); results keep the input order."""
        items = list(specs)
        if not items:
            return []
        self.http._http()  # initialise the shared client before threads use it
        if self.max_workers <= 1 or len(items) == 1:
            return [self.fetch(s, refresh=refresh) for s in items]
        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            return list(pool.map(lambda s: self.fetch(s, refresh=refresh), items))

    def read_csv_bytes(self, fetched: FetchedArchive) -> bytes:
        if not fetched.ok or fetched.local_path is None:
            raise ValueError(f"archive not available: {fetched.url} ({fetched.status})")
        return read_zip_csv(fetched.local_path)


def zip_single_csv(name: str, content: bytes) -> bytes:
    """Build an in-memory zip (used by tests to serve archive bytes)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name, content)
    return buf.getvalue()

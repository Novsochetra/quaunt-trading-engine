"""Shared helpers for Engine 02 tests (recorded fixtures + clearly synthetic records)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from quantlab.news.fetch import Fetcher, FetchResult
from quantlab.news.models import ArticleRecord
from quantlab.news.sources import SOURCES

FIXTURES = Path(__file__).parent / "fixtures"
# Real retrieval time of the recorded fixtures (see fixtures/README.md).
RETRIEVED_AT = datetime(2026, 12, 11, 10, 0, 16, tzinfo=UTC)

FIXTURE_FOR_SOURCE = {
    "fed_press_monetary": "fed_press_monetary.xml",
    "fed_press_all": "fed_press_all.xml",
    "sec_press": "sec_press.rss",
    "ecb_press": "ecb_press.xml",
    "boe_news": "boe.xml",
    "bea_releases": "bea.xml",
    "bitcoincore_org": "bitcoincore.xml",
    "bitcoinops": "bitcoinops.xml",
    "cointelegraph": "cointelegraph.xml",
    "theblock": "theblock.xml",
    "bitcoinmagazine": "bitcoinmagazine.xml",
    "newsbtc": "newsbtc.xml",
    "fed_fomc_calendar": "fed_fomccalendars.htm",
    "ecb_mp_calendar": "ecb_mgcgc_calendar.htm",
    "bea_release_schedule": "bea_schedule.htm",
}
URL_TO_FIXTURE = {
    s.url: FIXTURE_FOR_SOURCE[s.source_id] for s in SOURCES if s.source_id in FIXTURE_FOR_SOURCE
}


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def fixture_fetcher(fail: dict[str, int] | None = None) -> Fetcher:
    """Offline fetcher: registry URL -> recorded fixture; other URLs -> HTTP 404 (or ``fail``)."""
    fail = fail or {}

    def fetch(url: str) -> FetchResult:
        if url in fail:
            return FetchResult(url, fail[url], b"")
        name = URL_TO_FIXTURE.get(url)
        if name is None:
            return FetchResult(url, 404, b"")
        return FetchResult(url, 200, fixture_bytes(name))

    return fetch


class StepClock:
    """Deterministic clock advancing ``step`` per call."""

    def __init__(self, start: datetime, step: timedelta = timedelta(milliseconds=1)) -> None:
        self.now = start
        self.step = step

    def __call__(self) -> datetime:
        current = self.now
        self.now = self.now + self.step
        return current


def synthetic_article(
    n: int,
    headline: str,
    *,
    publisher: str = "Synthetic Wire",
    source_type: str = "secondary_news",
    url: str | None = None,
    published_at: datetime | None = None,
    discovered_at: datetime | None = None,
    official_domains: tuple[str, ...] = (),
    links: tuple[str, ...] = (),
    summary: str | None = None,
    precision: str | None = "second",
) -> ArticleRecord:
    """A clearly synthetic article record (example.* domains) for pure-function tests."""
    base = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    url = url or f"https://synthetic-{publisher.lower().replace(' ', '-')}.example/{n}"
    return ArticleRecord(
        article_id=f"art_synthetic_{n}",
        source_id=f"synthetic_{publisher.lower().replace(' ', '_')}",
        publisher=publisher,
        source_type=source_type,  # type: ignore[arg-type]  # synthetic
        url=url,
        canonical_url=url,
        headline=headline,
        summary=summary,
        published_at=published_at if published_at is not None else base,
        published_precision=precision,  # type: ignore[arg-type]
        discovered_at=discovered_at or base + timedelta(minutes=5),
        links=links,
        official_domains=official_domains,
    )

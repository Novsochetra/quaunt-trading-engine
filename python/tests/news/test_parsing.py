"""Canonical URLs, timestamp parsing and RSS/Atom parsing against recorded real feeds."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from quantlab.news.feeds import FeedParseError, parse_feed
from quantlab.news.timeparse import parse_feed_datetime
from quantlab.news.urls import InvalidUrlError, canonical_url, host_matches
from tests.news._helpers import fixture_bytes

# ----------------------------------------------------------------------------- canonical URL


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "https://cointelegraph.com/news/washington-judge-rules-coinbase-staking-service-not-securities"
            "?utm_source=rss_feed&utm_medium=rss&utm_campaign=rss_partner_inbound",
            "https://cointelegraph.com/news/washington-judge-rules-coinbase-staking-service-not-securities",
        ),
        ("HTTP://WWW.Example.COM:80/Path/?b=2&a=1#frag", "https://www.example.com/Path?a=1&b=2"),
        (
            "https://www.ecb.europa.eu//press/inter/x.en.html",
            "https://www.ecb.europa.eu/press/inter/x.en.html",
        ),
        ("https://example.com", "https://example.com/"),
        ("https://example.com/a?fbclid=x&gclid=y&id=7", "https://example.com/a?id=7"),
        ("https://example.com:8443/a", "https://example.com:8443/a"),
        (
            "https://www.bbc.co.uk/news/articles/c34?at_medium=RSS&at_campaign=rss",
            "https://www.bbc.co.uk/news/articles/c34",
        ),
    ],
)
def test_canonical_url(raw: str, expected: str) -> None:
    assert canonical_url(raw) == expected


def test_canonical_url_http_and_https_are_one_identity() -> None:
    assert canonical_url("http://www.boj.or.jp/en/x.htm") == canonical_url(
        "https://www.boj.or.jp/en/x.htm/"
    )


def test_canonical_url_resolves_relative_and_rejects_non_http() -> None:
    assert (
        canonical_url("/en/download", "https://bitcoincore.org/en/2026/11/20/x/")
        == "https://bitcoincore.org/en/download"
    )
    with pytest.raises(InvalidUrlError):
        canonical_url("mailto:someone@example.com")
    with pytest.raises(InvalidUrlError):
        canonical_url("relative/only")


def test_host_matches_subdomains_only() -> None:
    assert host_matches("www.federalreserve.gov", ("federalreserve.gov",))
    assert host_matches("federalreserve.gov", ("federalreserve.gov",))
    assert not host_matches("federalreserve.gov.evil.example", ("federalreserve.gov",))
    assert not host_matches("notfederalreserve.gov", ("federalreserve.gov",))


# ----------------------------------------------------------------------------- timestamps


@pytest.mark.parametrize(
    ("raw", "expected", "precision"),
    [
        ("Wed, 9 Dec 2026 19:00:00 GMT", datetime(2026, 12, 9, 19, tzinfo=UTC), "second"),
        ("Thu, 10 Dec 2026 08:30:00 EST", datetime(2026, 12, 10, 13, 30, tzinfo=UTC), "second"),
        ("Wed, 09 Dec 2026 15:00:00 Z", datetime(2026, 12, 9, 15, tzinfo=UTC), "second"),
        ("Thu, 10 Dec 2026 08:00:00 +0100", datetime(2026, 12, 10, 7, tzinfo=UTC), "second"),
        ("Fri, 20 Nov 2026 00:00:00 -0500", datetime(2026, 11, 20, 5, tzinfo=UTC), "day"),
        ("2026-12-08T00:00:00+00:00", datetime(2026, 12, 8, tzinfo=UTC), "day"),
        ("2026-12-09T14:06:05Z", datetime(2026, 12, 9, 14, 6, 5, tzinfo=UTC), "second"),
    ],
)
def test_parse_feed_datetime(raw: str, expected: datetime, precision: str) -> None:
    assert parse_feed_datetime(raw) == (expected, precision)


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "not a date",
        "Wed, 09 Dec 2026 15:00:00",
        "2026-12-09T14:06:05",
        "Wed, 09 Dec 2026 15:00:00 XYZ",
    ],
)
def test_unknown_or_naive_timestamps_stay_unknown(raw: str | None) -> None:
    assert parse_feed_datetime(raw) == (None, None)


# ----------------------------------------------------------------------------- feeds


def test_parse_fed_monetary_feed() -> None:
    feed = parse_feed(
        fixture_bytes("fed_press_monetary.xml"),
        "https://www.federalreserve.gov/feeds/press_monetary.xml",
    )
    assert feed.feed_format == "rss" and len(feed.items) == 15 and feed.skipped == 0
    first = feed.items[0]
    assert first.headline == "Federal Reserve issues FOMC statement"
    assert (
        first.url == "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261209a.htm"
    )
    assert first.published_raw == "Wed, 9 Dec 2026 19:00:00 GMT"
    assert first.published_at == datetime(2026, 12, 9, 19, tzinfo=UTC)
    assert first.categories == ("Monetary Policy",)
    assert first.raw_payload.startswith("<item>") and "monetary20261209a.htm" in first.raw_payload


def test_parse_atom_feed_with_day_precision() -> None:
    feed = parse_feed(fixture_bytes("bitcoinops.xml"), "https://bitcoinops.org/feed.xml")
    assert feed.feed_format == "atom" and len(feed.items) == 2
    item = feed.items[0]
    assert item.headline == "Bitcoin Optech Newsletter #434 Recap Podcast"
    assert item.url == "https://bitcoinops.org/en/podcast/2026/12/08/"
    assert item.published_field == "published"
    assert item.published_precision == "day"
    assert "https://bitcoinops.org/en/newsletters/2026/12/04/" in item.links


def test_parse_rss_resolves_relative_links_and_keeps_original_url() -> None:
    core = parse_feed(fixture_bytes("bitcoincore.xml"), "https://bitcoincore.org/en/rss.xml").items[
        0
    ]
    assert core.headline == "Bitcoin Core 30.5 released"
    assert "https://bitcoincore.org/en/download" in core.links
    ct = parse_feed(fixture_bytes("cointelegraph.xml"), "https://cointelegraph.com/rss").items[0]
    assert "utm_source=rss_feed" in ct.url  # original URL preserved exactly
    nbtc = parse_feed(fixture_bytes("newsbtc.xml"), "https://www.newsbtc.com/feed/").items[0]
    assert any(link.startswith("https://dfi.wa.gov/") for link in nbtc.links)


@pytest.mark.parametrize(
    ("name", "count"),
    [
        ("fed_press_all.xml", 5),
        ("sec_press.rss", 3),
        ("ecb_press.xml", 15),
        ("boe.xml", 3),
        ("bea.xml", 3),
        ("theblock.xml", 6),
        ("bitcoinmagazine.xml", 2),
        ("newsbtc.xml", 2),
        ("cointelegraph.xml", 5),
    ],
)
def test_all_recorded_feeds_parse_with_timestamps(name: str, count: int) -> None:
    feed = parse_feed(fixture_bytes(name), "https://example.invalid/feed")
    assert len(feed.items) == count
    assert all(i.published_at is not None and i.published_at.tzinfo is not None for i in feed.items)


def test_entity_expansion_is_rejected_synthetic() -> None:
    synthetic_bomb = (
        b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;">]>'
        b"<rss><channel><item><title>&lol2;</title><link>https://x.example/</link></item></channel></rss>"
    )
    with pytest.raises(FeedParseError):
        parse_feed(synthetic_bomb, "https://x.example/feed")


def test_malformed_and_unknown_documents_raise() -> None:
    with pytest.raises(FeedParseError):
        parse_feed(b"<html><body>not a feed</body></html>", "https://x.example/")
    with pytest.raises(FeedParseError):
        parse_feed(b"<rss><channel><item>", "https://x.example/")


def test_items_without_link_or_title_are_skipped_synthetic() -> None:
    doc = (
        b"<rss><channel><item><title>synthetic no link</title></item>"
        b"<item><title>synthetic ok</title><link>https://x.example/a</link></item></channel></rss>"
    )
    feed = parse_feed(doc, "https://x.example/feed")
    assert [i.headline for i in feed.items] == ["synthetic ok"]
    assert feed.skipped == 1
    assert feed.items[0].published_at is None  # no date -> unknown, never invented

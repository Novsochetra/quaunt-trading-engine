"""Internal (non-contract) data structures of Engine 02."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from quantlab.news.timeparse import Precision

SourceType = Literal[
    "primary_official", "primary_company", "secondary_news", "aggregator", "social"
]
SourceKind = Literal["feed", "fomc_calendar", "ecb_calendar", "bea_schedule"]
Category = Literal[
    "monetary_policy",
    "macro_release",
    "institutional_etf",
    "regulation_legal",
    "geopolitical",
    "crypto_ecosystem",
    "exchange_incident",
    "hack_exploit",
    "protocol_development",
    "bitcoin_network",
    "cross_market",
    "other",
]
VerificationStatus = Literal[
    "unverified", "corroborated", "verified_primary", "disputed", "retracted"
]
PRIMARY_SOURCE_TYPES: frozenset[str] = frozenset({"primary_official", "primary_company"})


@dataclass(frozen=True)
class SourceSpec:
    """A registered news / calendar source (persisted to ``news_sources``)."""

    source_id: str
    name: str
    publisher: str  # independent publisher identity (used for corroboration counts)
    kind: SourceKind
    url: str
    source_type: SourceType
    official_domains: tuple[str, ...] = ()  # domains on which this publisher is primary
    geography: tuple[str, ...] = ()
    category_hint: Category | None = None
    enabled: bool = True
    status_note: str | None = None  # e.g. reachability probe result
    license_notes: str = "Public website/feed; headlines + links + source summaries only."


@dataclass(frozen=True)
class FeedItem:
    """One item parsed from an RSS/Atom document (before persistence)."""

    url: str
    guid: str | None
    headline: str
    summary: str | None
    published_at: datetime | None
    published_raw: str | None
    published_precision: Precision | None
    published_field: str | None  # pubDate | dc:date | published | updated
    categories: tuple[str, ...]
    links: tuple[str, ...]  # outbound links found in description/content (absolute)
    raw_payload: str  # the item's XML as received


@dataclass(frozen=True)
class ArticleRecord:
    """A stored article as used by grouping, classification and verification."""

    article_id: str
    source_id: str
    publisher: str
    source_type: SourceType
    url: str
    canonical_url: str
    headline: str
    summary: str | None
    published_at: datetime | None
    published_precision: Precision | None
    discovered_at: datetime
    links: tuple[str, ...] = ()
    category_hint: Category | None = None
    geography_hint: tuple[str, ...] = ()
    official_domains: tuple[str, ...] = ()
    headline_history: tuple[str, ...] = field(default=())  # earlier/later observed headlines

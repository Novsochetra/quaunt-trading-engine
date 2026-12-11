"""Point-in-time (look-ahead-safe) rules for news events and event-study alignment.

Two clocks are kept apart everywhere:

* **source time** - ``published_at`` (source-stated, may be unknown), ``scheduled_time``,
  ``release_time``;
* **system knowledge time** - ``discovered_at`` (collector first saw the article), calendar
  ``known_at``, verification ``checked_at``.

Rules (``news.pit@1``):

1. *Visibility*: a historical view ``as_of = T`` contains only articles with
   ``discovered_at <= T``, calendar versions with ``known_at <= T`` and verification records with
   ``checked_at <= T``. An event whose first article was discovered after ``T`` is invisible;
   events are re-classified/re-summarised from their visible articles only.
2. *Article availability* (when the information was public):
   ``published_at`` if known and ``<= discovered_at``; when the source only states a date
   (local midnight, ``precision='day'``) the end of that local day, capped at
   ``discovered_at``; otherwise (unknown or later than discovery) ``discovered_at``.
3. *Event alignment*: a scheduled event (matched to a known official calendar entry) aligns on
   the calendar ``release_time`` if known, else ``scheduled_time``; an unscheduled event aligns
   on the earliest availability time of its visible articles.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from quantlab.common.hashing import deterministic_id
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import to_iso_z
from quantlab.contracts.generated.event_study_request_schema import EventStudyRequest
from quantlab.contracts.generated.news_event_schema import NewsEvent
from quantlab.news.classify import CalendarRef, Classification, classify, match_calendar
from quantlab.news.dedup import DEDUP_VERSION
from quantlab.news.models import PRIMARY_SOURCE_TYPES, ArticleRecord, VerificationStatus

PIT_VERSION = "news.pit@1"
EVENT_PRODUCER = "engine02.news.events"
EVENT_PRODUCER_VERSION = "1.0.0"
SUMMARY_MAX_CHARS = 500

Alignment = Literal["published_at", "discovered_at", "scheduled_time", "release_time"]

DEFAULT_STUDY_METRICS = (
    "log_return",
    "realized_volatility",
    "volume",
    "funding_rate",
    "open_interest",
)


def article_available_at(article: ArticleRecord) -> tuple[datetime, Alignment]:
    """Rule 2: when the article's information became public (look-ahead safe)."""
    if article.published_at is None:
        return article.discovered_at, "discovered_at"
    candidate = article.published_at
    if article.published_precision == "day":
        candidate = article.published_at + timedelta(days=1)
    if candidate <= article.discovered_at:
        return candidate, "published_at"
    return article.discovered_at, "discovered_at"


def visible_articles(articles: Sequence[ArticleRecord], as_of: datetime) -> list[ArticleRecord]:
    return [a for a in articles if a.discovered_at <= as_of]


def article_text(article: ArticleRecord) -> str:
    return f"{article.headline}\n{article.summary or ''}"


def article_calendar_match(
    article: ArticleRecord, calendar: Sequence[CalendarRef]
) -> CalendarRef | None:
    available, _ = article_available_at(article)
    return match_calendar(article_text(article), available, article.discovered_at, calendar)


@dataclass(frozen=True)
class EventView:
    event_id: str
    articles: tuple[ArticleRecord, ...]
    lead: ArticleRecord
    classification: Classification
    calendar: CalendarRef | None
    available_at: datetime
    alignment: Alignment
    first_published_at: datetime | None
    first_discovered_at: datetime


def lead_article(
    articles: Sequence[ArticleRecord], release_url: str | None = None
) -> ArticleRecord:
    """The official release itself (calendar ``release_url``) if present, else the earliest
    primary-source article, else the earliest available article."""

    def key(a: ArticleRecord) -> tuple[datetime, str]:
        return (article_available_at(a)[0], a.article_id)

    if release_url is not None:
        for a in articles:
            if a.canonical_url == release_url:
                return a
    primaries = [a for a in articles if a.source_type in PRIMARY_SOURCE_TYPES]
    return min(primaries or articles, key=key)


def build_event_view(
    event_id: str,
    articles: Sequence[ArticleRecord],
    calendar: Sequence[CalendarRef],
    as_of: datetime,
) -> EventView | None:
    """Event state from the information visible at ``as_of`` (None if nothing is visible)."""
    visible = sorted(
        visible_articles(articles, as_of), key=lambda a: (a.discovered_at, a.article_id)
    )
    if not visible:
        return None
    known_calendar = [c for c in calendar if c.known_at <= as_of]
    # Scheduled-ness: an article matches a calendar series only if the schedule was known when
    # the article was discovered. The anchor time comes from the latest version of that series
    # known at ``as_of`` (e.g. a later version that added the actual release time).
    matches = [m for a in visible if (m := article_calendar_match(a, known_calendar)) is not None]
    cal: CalendarRef | None = None
    if matches:
        series = min(matches, key=lambda c: (c.anchor_time, c.event_id)).series_key
        cal = max(
            (c for c in known_calendar if c.series_key == series),
            key=lambda c: (c.known_at, c.event_id),
        )
    lead = lead_article(visible, cal.release_url if cal else None)
    geo: list[str] = sorted({g for a in visible for g in a.geography_hint})
    cls = classify(
        [a.headline for a in visible], lead.summary, lead.category_hint, geography_hint=geo
    )
    if cal is not None:
        available_at = cal.anchor_time
        alignment: Alignment = "release_time" if cal.anchor_is_release else "scheduled_time"
    else:
        available_at, alignment = min(
            (article_available_at(a) for a in visible), key=lambda x: x[0]
        )
    published = [a.published_at for a in visible if a.published_at is not None]
    return EventView(
        event_id=event_id,
        articles=tuple(visible),
        lead=lead,
        classification=cls,
        calendar=cal,
        available_at=available_at,
        alignment=alignment,
        first_published_at=min(published) if published else None,
        first_discovered_at=min(a.discovered_at for a in visible),
    )


def to_news_event(
    view: EventView,
    verification_status: VerificationStatus,
    primary_source_url: str | None,
    created_at: datetime,
) -> NewsEvent:
    cls = view.classification
    summary = view.lead.summary[:SUMMARY_MAX_CHARS] if view.lead.summary else None
    notes = (
        f"{cls.version}; {DEDUP_VERSION}; {PIT_VERSION}; alignment={view.alignment}"
        f" at {to_iso_z(view.available_at)}"
        + (f"; calendar={view.calendar.series_key}" if view.calendar else "")
    )
    payload: dict[str, Any] = {
        "event_id": view.event_id,
        "canonical_title": view.lead.headline,
        "summary": summary,
        "category": cls.category,
        "event_type": cls.event_type,
        "scheduled": view.calendar is not None,
        "assets": list(cls.assets),
        "entities": [{"name": e.name, "type": e.type} for e in cls.entities],
        "geography": list(cls.geography),
        "first_published_at": to_iso_z(view.first_published_at)
        if view.first_published_at
        else None,
        "first_discovered_at": to_iso_z(view.first_discovered_at),
        "articles": [
            {
                "article_id": a.article_id,
                "url": a.url,
                "canonical_url": a.canonical_url,
                "source_name": a.publisher,
                "source_type": a.source_type,
                "published_at": to_iso_z(a.published_at) if a.published_at else None,
                "discovered_at": to_iso_z(a.discovered_at),
                "headline": a.headline,
            }
            for a in view.articles
        ],
        "verification_status": verification_status,
        "primary_source_url": primary_source_url,
        "provenance": provenance(
            EVENT_PRODUCER,
            EVENT_PRODUCER_VERSION,
            sources=[
                {
                    "kind": "url",
                    "ref": a.url,
                    "content_hash": None,
                    "retrieved_at": to_iso_z(a.discovered_at),
                }
                for a in view.articles
            ],
            created_at=created_at,
            notes=notes,
        ),
    }
    return NewsEvent.model_validate(payload)


def build_event_study_request(
    *,
    event_id: str,
    event_time: datetime,
    alignment: Alignment,
    instrument: dict[str, str],
    timeframe: str,
    pre_window_bars: int,
    post_window_bars: int,
    metrics: Sequence[str] = DEFAULT_STUDY_METRICS,
    baseline: str = "matched_random_times",
    created_at: datetime,
    source_refs: Sequence[dict[str, Any]] = (),
) -> EventStudyRequest:
    """Deterministic (idempotent) EventStudyRequest for Engine 03."""
    request_id = deterministic_id(
        "esr",
        event_id,
        instrument,
        timeframe,
        alignment,
        to_iso_z(event_time),
        pre_window_bars,
        post_window_bars,
        list(metrics),
        baseline,
    )
    return EventStudyRequest.model_validate(
        {
            "request_id": request_id,
            "event_id": event_id,
            "instrument": instrument,
            "timeframe": timeframe,
            "event_time": to_iso_z(event_time),
            "alignment": alignment,
            "pre_window_bars": pre_window_bars,
            "post_window_bars": post_window_bars,
            "metrics": list(metrics),
            "baseline": baseline,
            "provenance": provenance(
                EVENT_PRODUCER,
                EVENT_PRODUCER_VERSION,
                sources=list(source_refs),
                created_at=created_at,
                notes=f"{PIT_VERSION}; event_time = availability time ({alignment})",
            ),
        }
    )

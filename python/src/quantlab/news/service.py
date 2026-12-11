"""Engine 02 orchestration: collection, grouping, classification, verification, calendar sync,
point-in-time queries and event-study hand-off.

Services take an open connection and never commit; callers (CLI) own the transaction. Each
source is processed inside a SAVEPOINT so one failing source does not lose the others.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from quantlab.common.contract_store import audit, publish
from quantlab.common.hashing import deterministic_id, sha256_bytes
from quantlab.common.log import get_logger, log_event
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import Clock, ensure_utc, system_clock, to_iso_z
from quantlab.contracts import from_payload, to_payload
from quantlab.contracts.generated.economic_calendar_event_schema import EconomicCalendarEvent
from quantlab.contracts.generated.event_study_request_schema import EventStudyRequest
from quantlab.contracts.generated.news_event_schema import NewsEvent
from quantlab.contracts.generated.source_verification_schema import SourceVerification
from quantlab.news import repository as repo
from quantlab.news.calendar import PARSERS, ConsensusProvider, StoredVersion, build_version
from quantlab.news.classify import CLASSIFIER_VERSION, classify
from quantlab.news.dedup import DEDUP_VERSION, GroupingFeatures, best_event, match_articles, tokens
from quantlab.news.feeds import FeedParseError, parse_feed
from quantlab.news.fetch import Fetcher
from quantlab.news.models import (
    PRIMARY_SOURCE_TYPES,
    ArticleRecord,
    SourceSpec,
    VerificationStatus,
)
from quantlab.news.pit import (
    DEFAULT_STUDY_METRICS,
    Alignment,
    EventView,
    article_available_at,
    article_calendar_match,
    build_event_study_request,
    build_event_view,
    to_news_event,
)
from quantlab.news.sources import CALENDAR_KINDS, FEED_KINDS, SOURCES, get_source
from quantlab.news.urls import canonical_url
from quantlab.news.verify import VERIFIER_VERSION, VerificationResult, verify_articles

log = get_logger(__name__)
Conn = repo.Conn

VERIFICATION_PRODUCER = "engine02.news.verification"
SYSTEM_VERIFIER_ID = "engine02.rules"
SETTLE_AFTER = timedelta(hours=72)
CANDIDATE_WINDOW_DAYS = 4  # >= 72h near-duplicate window + day-precision slack
CALENDAR_REFRESH_WINDOW = timedelta(days=2)


# ============================================================================ collection
@dataclass
class SourceRunStats:
    source_id: str
    status: str
    items: int = 0
    new: int = 0
    duplicates: int = 0
    revised: int = 0
    skipped: int = 0
    error: str | None = None


@dataclass
class CollectResult:
    sources: list[SourceRunStats] = field(default_factory=list)
    new_article_ids: list[str] = field(default_factory=list)
    revised_article_ids: list[str] = field(default_factory=list)
    events_created: int = 0
    articles_grouped: int = 0
    verifications_recorded: int = 0
    events_published: int = 0


def _selected(kinds: frozenset[str], source_ids: Sequence[str] | None) -> list[SourceSpec]:
    if source_ids:
        specs = [get_source(s) for s in source_ids]
        bad = [s.source_id for s in specs if s.kind not in kinds]
        if bad:
            raise ValueError(f"sources of the wrong kind for this command: {bad}")
        return specs
    return [s for s in SOURCES if s.enabled and s.kind in kinds]


def ingest_feed_document(
    conn: Conn,
    source: SourceSpec,
    content: bytes,
    discovered_at: datetime,
    job_id: str | None = None,
) -> tuple[SourceRunStats, list[str], list[str]]:
    """Parse and store one fetched feed document.

    Returns stats, new article ids and ids of articles whose headline/summary/date changed.
    """
    parsed = parse_feed(content, source.url)
    stats = SourceRunStats(source.source_id, "ok", items=len(parsed.items), skipped=parsed.skipped)
    new_ids: list[str] = []
    revised_ids: list[str] = []
    for item in parsed.items:
        article_id, outcome = repo.insert_article(conn, source, item, discovered_at, job_id)
        if outcome == "new":
            stats.new += 1
            new_ids.append(article_id)
        elif outcome == "revised":
            stats.revised += 1
            revised_ids.append(article_id)
        else:  # duplicate or variant (same content via another feed / markup)
            stats.duplicates += 1
    return stats, new_ids, revised_ids


def collect(
    conn: Conn,
    fetcher: Fetcher,
    *,
    source_ids: Sequence[str] | None = None,
    clock: Clock = system_clock,
    publish_settled: bool = True,
) -> CollectResult:
    """Fetch feeds, store articles idempotently, group/classify/verify the new ones."""
    repo.sync_sources(conn, SOURCES)
    result = CollectResult()
    for source in _selected(FEED_KINDS, source_ids):
        started = clock()
        job_id = repo.start_job(
            conn, "news.collect", {"news_source_id": source.source_id, "url": source.url}, started
        )
        conn.execute("SAVEPOINT news_source")
        fetched = fetcher(source.url)
        discovered_at = ensure_utc(clock())
        payload_hash = sha256_bytes(fetched.content) if fetched.content else None
        try:
            if not fetched.ok:
                raise _FetchError(fetched.error or f"http_{fetched.status_code}")
            stats, new_ids, revised_ids = ingest_feed_document(
                conn, source, fetched.content, discovered_at, job_id
            )
            conn.execute("RELEASE SAVEPOINT news_source")
            result.new_article_ids.extend(new_ids)
            result.revised_article_ids.extend(revised_ids)
        except (_FetchError, FeedParseError, ValueError) as exc:
            conn.execute("ROLLBACK TO SAVEPOINT news_source")
            stats = SourceRunStats(source.source_id, "failed", error=str(exc))
        status_txt = "ok" if stats.status == "ok" else (stats.error or "failed")[:200]
        repo.record_fetch_status(conn, source.source_id, discovered_at, status_txt)
        repo.finish_job(
            conn,
            job_id,
            status="succeeded" if stats.status == "ok" else "failed",
            finished_at=clock(),
            rows=stats.new,
            result={
                **stats.__dict__,
                "http_status": fetched.status_code,
                "payload_sha256": payload_hash,
            },
            error=stats.error,
        )
        log_event(log, "news.source.collected", **stats.__dict__)
        result.sources.append(stats)
    process = process_new_articles(conn, result.new_article_ids, now=clock())
    result.events_created, result.articles_grouped, result.verifications_recorded = process
    # Corrections/retractions of already-grouped articles re-run the rules for their events.
    revised_events = sorted(
        {e for a in result.revised_article_ids if (e := repo.article_event(conn, a)) is not None}
    )
    result.verifications_recorded += refresh_events(conn, revised_events, now=clock())
    if publish_settled:
        result.events_published = publish_settled_events(conn, now=clock())
    return result


class _FetchError(RuntimeError):
    pass


# ============================================================================ grouping
def _features(article: ArticleRecord, calendar_series: str | None) -> GroupingFeatures:
    cls = classify(
        [article.headline], article.summary, article.category_hint, article.geography_hint
    )
    cited: set[str] = set()
    for link in article.links:
        try:
            cited.add(canonical_url(link))
        except ValueError:
            continue
    return GroupingFeatures(
        article_id=article.article_id,
        publisher=article.publisher,
        canonical_url=article.canonical_url,
        time=article_available_at(article)[0],
        tokens=tokens(article.headline),
        entities=frozenset(e.name for e in cls.entities),
        category=cls.category,
        calendar_series=calendar_series,
        cited=frozenset(cited),
        is_primary=article.source_type in PRIMARY_SOURCE_TYPES,
    )


def process_new_articles(
    conn: Conn, article_ids: Sequence[str], now: datetime
) -> tuple[int, int, int]:
    """Assign new articles to events (deterministic order), then refresh touched events.

    Returns ``(events_created, articles_grouped_into_existing, verifications_recorded)``.
    """
    articles = repo.load_articles(conn, article_ids)
    articles.sort(key=lambda a: (a.discovered_at, article_available_at(a)[0], a.article_id))
    calendar = repo.calendar_refs(conn)
    cache: dict[str, GroupingFeatures] = {}

    def featurize(a: ArticleRecord) -> GroupingFeatures:
        if a.article_id not in cache:
            cal = article_calendar_match(a, calendar)
            cache[a.article_id] = _features(a, cal.series_key if cal else None)
        return cache[a.article_id]

    created = joined = 0
    touched: list[str] = []
    for art in articles:
        if repo.article_event(conn, art.article_id) is not None:
            continue
        new_f = featurize(art)
        cand_ids = repo.candidate_event_ids(
            conn, new_f.time, CANDIDATE_WINDOW_DAYS, art.canonical_url, sorted(new_f.cited)
        )
        members = repo.load_event_articles(conn, cand_ids) if cand_ids else {}
        cand_features = {ev: [featurize(m) for m in arts] for ev, arts in members.items()}
        chosen = best_event(new_f, cand_features, repo.event_order(conn, cand_ids))
        if chosen is None:
            event_id = deterministic_id("nev", art.article_id)
            repo.create_event_stub(conn, event_id, art, now)
            repo.link_article(
                conn,
                article_id=art.article_id,
                event_id=event_id,
                method="seed",
                score=None,
                matched_article_id=None,
                linked_at=now,
            )
            created += 1
        else:
            event_id, match = chosen
            matched = next(
                (
                    f.article_id
                    for f in cand_features[event_id]
                    if _same_match(new_f, f, match.method)
                ),
                None,
            )
            repo.link_article(
                conn,
                article_id=art.article_id,
                event_id=event_id,
                method=match.method,
                score=match.score,
                matched_article_id=matched,
                linked_at=now,
            )
            joined += 1
        if event_id not in touched:
            touched.append(event_id)
    verifications = refresh_events(conn, touched, now)
    return created, joined, verifications


def _same_match(a: GroupingFeatures, b: GroupingFeatures, method: str) -> bool:
    m = match_articles(a, b)
    return m is not None and m.method == method


# ============================================================================ refresh / verify
def _system_verification(
    event_id: str, result: VerificationResult, checked_at: datetime
) -> SourceVerification:
    verification_id = deterministic_id(
        "sv", event_id, result.evidence_hash(), "system", to_iso_z(checked_at)
    )
    return _verification_model(
        verification_id=verification_id,
        event_id=event_id,
        status=result.status,
        primary_source_url=result.primary_source_url,
        corroborating_urls=list(result.corroborating_urls),
        count=result.independent_source_count,
        conflicts=list(result.conflicting_claims),
        method=list(result.method),
        verified_by={"type": "system", "id": SYSTEM_VERIFIER_ID},
        checked_at=checked_at,
        notes=result.notes,
    )


def _verification_model(
    *,
    verification_id: str,
    event_id: str,
    status: str,
    primary_source_url: str | None,
    corroborating_urls: list[str],
    count: int,
    conflicts: list[str],
    method: list[str],
    verified_by: dict[str, str],
    checked_at: datetime,
    notes: str | None,
) -> SourceVerification:
    return SourceVerification.model_validate(
        {
            "verification_id": verification_id,
            "event_id": event_id,
            "status": status,
            "primary_source_url": primary_source_url,
            "corroborating_urls": corroborating_urls,
            "independent_source_count": count,
            "conflicting_claims": conflicts,
            "method": method,
            "verified_by": verified_by,
            "checked_at": to_iso_z(checked_at),
            "notes": notes,
            "provenance": provenance(
                VERIFICATION_PRODUCER,
                "1.0.0",
                sources=[
                    {
                        "kind": "contract",
                        "ref": f"NewsEvent:{event_id}",
                        "content_hash": None,
                        "retrieved_at": None,
                    }
                ],
                created_at=checked_at,
                notes=VERIFIER_VERSION,
            ),
        }
    )


def refresh_events(conn: Conn, event_ids: Sequence[str], now: datetime) -> int:
    """Recompute classification/scheduling/verification of events from all their articles.

    A new system ``SourceVerification`` is recorded only when the evidence changed. A human
    verification is not superseded by the system unless new articles joined since or the rules
    detect a retraction.
    """
    if not event_ids:
        return 0
    calendar = repo.calendar_refs(conn)
    members = repo.load_event_articles(conn, event_ids)
    recorded = 0
    for event_id in event_ids:
        arts = members.get(event_id) or []
        view = build_event_view(event_id, arts, calendar, as_of=repo.FAR_FUTURE)
        if view is None:
            continue
        result = verify_articles(view.articles, view.lead)
        latest = repo.latest_verification(conn, event_id)
        human_holds = (
            latest is not None
            and latest["verified_by_type"] == "human"
            and latest["article_count"] >= len(view.articles)
            and result.status != "retracted"  # a retraction always supersedes
        )
        if not human_holds and (
            latest is None
            or latest["evidence_hash"] != result.evidence_hash()
            or latest["verified_by_type"] == "human"
        ):
            model = _system_verification(event_id, result, now)
            _store_verification(conn, model, result.evidence_hash(), len(view.articles))
            recorded += 1
            latest = repo.latest_verification(conn, event_id)
        assert latest is not None
        _write_event(conn, view, latest["status"], latest["primary_source_url"], now)
    return recorded


def _store_verification(
    conn: Conn, model: SourceVerification, evidence_hash: str, article_count: int
) -> None:
    payload = to_payload(model)
    repo.insert_verification(conn, payload, evidence_hash, article_count)
    publish(conn, model)


def _write_event(
    conn: Conn, view: EventView, status: str, primary_url: str | None, now: datetime
) -> None:
    cls = view.classification
    repo.update_event(
        conn,
        {
            "event_id": view.event_id,
            "canonical_title": view.lead.headline,
            "summary": view.lead.summary[:500] if view.lead.summary else None,
            "category": cls.category,
            "event_type": cls.event_type,
            "scheduled": view.calendar is not None,
            "calendar_event_id": view.calendar.event_id if view.calendar else None,
            "entities": [{"name": e.name, "type": e.type} for e in cls.entities],
            "geography": list(cls.geography),
            "first_published_at": view.first_published_at,
            "first_discovered_at": view.first_discovered_at,
            "available_at": view.available_at,
            "alignment": view.alignment,
            "verification_status": status,
            "primary_source_url": primary_url,
            "article_count": len(view.articles),
            "classifier_version": CLASSIFIER_VERSION,
            "dedup_version": DEDUP_VERSION,
            "updated_at": now,
        },
        cls.assets,
    )


def reverify_all(conn: Conn, now: datetime) -> int:
    ids = [
        r["event_id"]
        for r in conn.execute("SELECT event_id FROM news_events ORDER BY event_id").fetchall()
    ]
    return refresh_events(conn, ids, now)


def record_human_verification(
    conn: Conn,
    *,
    event_id: str,
    status: VerificationStatus,
    reviewer_id: str,
    notes: str | None,
    now: datetime,
    primary_source_url: str | None = None,
) -> SourceVerification:
    """Human override of an event's verification status (audit-logged).

    This is the only path to set a status that the deterministic rules did not produce; it
    requires a named human reviewer. It cannot be called on behalf of an AI system.
    """
    if not reviewer_id.strip():
        raise ValueError("a human reviewer id is required")
    if not repo.event_exists(conn, event_id):
        raise KeyError(f"unknown news event {event_id}")
    arts = repo.load_event_articles(conn, [event_id])[event_id]
    view = build_event_view(event_id, arts, repo.calendar_refs(conn), repo.FAR_FUTURE)
    system = verify_articles(arts, view.lead if view else None)
    primary = primary_source_url if primary_source_url is not None else system.primary_source_url
    verification_id = deterministic_id("sv", event_id, status, "human", reviewer_id, to_iso_z(now))
    model = _verification_model(
        verification_id=verification_id,
        event_id=event_id,
        status=status,
        primary_source_url=primary,
        corroborating_urls=list(system.corroborating_urls),
        count=system.independent_source_count,
        conflicts=list(system.conflicting_claims),
        method=["human_review", *system.method],
        verified_by={"type": "human", "id": reviewer_id},
        checked_at=now,
        notes=notes,
    )
    evidence = deterministic_id("hv", verification_id)
    _store_verification(conn, model, evidence, len(arts))
    audit(
        conn,
        actor_type="human",
        actor_id=reviewer_id,
        action="news.verification.override",
        subject_type="NewsEvent",
        subject_id=event_id,
        details={
            "verification_id": verification_id,
            "status": status,
            "system_status": system.status,
            "notes": notes,
        },
    )
    conn.execute(
        "UPDATE news_events SET verification_status=%s, primary_source_url=%s, updated_at=%s WHERE event_id=%s",
        (status, primary, now, event_id),
    )
    return model


# ============================================================================ calendar
@dataclass
class CalendarSyncResult:
    sources: list[SourceRunStats] = field(default_factory=list)
    versions_created: int = 0
    unchanged: int = 0
    revisions: int = 0
    events_refreshed: int = 0


def ingest_calendar_document(
    conn: Conn,
    source: SourceSpec,
    content: bytes,
    known_at: datetime,
    providers: Sequence[ConsensusProvider] = (),
) -> tuple[int, int, int, list[datetime]]:
    """Parse a calendar page and store new point-in-time versions.

    Returns ``(versions_created, unchanged, revisions_of_existing_series, anchor_times)`` where
    ``anchor_times`` are the release/scheduled times of the new versions.
    """
    page = content.decode("utf-8", errors="replace")
    entries = PARSERS[source.kind](page, source.url)
    page_hash = sha256_bytes(content)
    created = unchanged = revisions = 0
    anchors: list[datetime] = []
    for entry in entries:
        latest_row = repo.latest_calendar_version(conn, entry.series_key)
        latest = (
            StoredVersion(
                latest_row["event_id"],
                latest_row["content_hash"],
                latest_row["status"],
                latest_row["actual"],
            )
            if latest_row
            else None
        )
        release_time = (
            repo.release_time_for_url(conn, entry.release_url) if entry.release_url else None
        )
        consensus = None
        provider_id = None
        for p in providers:
            value = p.consensus(entry.series_key)
            if value is not None:
                consensus, provider_id = value, p.provider_id
                break
        built = build_version(
            entry,
            source_url=source.url,
            page_hash=page_hash,
            known_at=known_at,
            latest=latest,
            release_time=release_time,
            consensus=consensus,
            consensus_provider=provider_id,
        )
        if built is None:
            unchanged += 1
            continue
        model, content_hash = built
        payload = to_payload(model)
        repo.insert_calendar_version(
            conn,
            payload=payload,
            series_key=entry.series_key,
            source_id=source.source_id,
            release_url=entry.release_url,
            match_terms=entry.match_terms,
            known_at=known_at,
            content_hash=content_hash,
        )
        publish(conn, model)
        created += 1
        anchors.append(release_time or entry.scheduled_time)
        if latest is not None:
            revisions += 1
    return created, unchanged, revisions, anchors


def calendar_sync(
    conn: Conn,
    fetcher: Fetcher,
    *,
    source_ids: Sequence[str] | None = None,
    clock: Clock = system_clock,
    providers: Sequence[ConsensusProvider] = (),
) -> CalendarSyncResult:
    repo.sync_sources(conn, SOURCES)
    result = CalendarSyncResult()
    anchors: list[datetime] = []
    for source in _selected(CALENDAR_KINDS, source_ids):
        job_id = repo.start_job(
            conn, "news.calendar_sync", {"news_source_id": source.source_id}, clock()
        )
        conn.execute("SAVEPOINT news_calendar")
        fetched = fetcher(source.url)
        known_at = ensure_utc(clock())
        stats = SourceRunStats(source.source_id, "ok")
        try:
            if not fetched.ok:
                raise _FetchError(fetched.error or f"http_{fetched.status_code}")
            created, unchanged, revisions, new_anchors = ingest_calendar_document(
                conn, source, fetched.content, known_at, providers
            )
            anchors.extend(new_anchors)
            conn.execute("RELEASE SAVEPOINT news_calendar")
            stats.items, stats.new, stats.duplicates, stats.revised = (
                created + unchanged,
                created,
                unchanged,
                revisions,
            )
            result.versions_created += created
            result.unchanged += unchanged
            result.revisions += revisions
        except (_FetchError, ValueError) as exc:
            conn.execute("ROLLBACK TO SAVEPOINT news_calendar")
            stats = SourceRunStats(source.source_id, "failed", error=str(exc))
        repo.record_fetch_status(
            conn,
            source.source_id,
            known_at,
            "ok" if stats.status == "ok" else (stats.error or "failed")[:200],
        )
        repo.finish_job(
            conn,
            job_id,
            status="succeeded" if stats.status == "ok" else "failed",
            finished_at=clock(),
            rows=stats.new,
            result={**stats.__dict__, "http_status": fetched.status_code},
            error=stats.error,
        )
        log_event(log, "news.calendar.synced", **stats.__dict__)
        result.sources.append(stats)
    # Events near changed calendar entries may become scheduled / get a release-time anchor.
    if anchors:
        near = repo.event_ids_near(conn, anchors, CALENDAR_REFRESH_WINDOW)
        refresh_events(conn, near, clock())
        result.events_refreshed = len(near)
    return result


def calendar_as_of(
    conn: Conn, as_of: datetime, start: datetime | None = None, end: datetime | None = None
) -> list[EconomicCalendarEvent]:
    """Latest calendar version per series that was known at ``as_of``."""
    return [
        from_payload(EconomicCalendarEvent, p)
        for p in repo.calendar_payloads_as_of(conn, ensure_utc(as_of), start, end)
    ]


# ============================================================================ point in time
def event_views_as_of(
    conn: Conn,
    as_of: datetime,
    *,
    since: datetime | None = None,
    limit: int | None = None,
) -> list[tuple[EventView, dict[str, Any] | None]]:
    as_of = ensure_utc(as_of)
    return event_views_as_of_ids(conn, repo.visible_event_ids(conn, as_of, since, limit), as_of)


def events_as_of(
    conn: Conn,
    as_of: datetime,
    *,
    since: datetime | None = None,
    limit: int | None = None,
    category: str | None = None,
) -> list[NewsEvent]:
    """NewsEvents exactly as the system knew them at ``as_of`` (look-ahead safe).

    Events first discovered after ``as_of`` are invisible; visible events contain only articles
    discovered by then, are re-classified from those, use calendar versions known by then and
    the latest verification checked by then (``unverified`` if none).
    """
    as_of = ensure_utc(as_of)
    out: list[NewsEvent] = []
    for view, ver in event_views_as_of(conn, as_of, since=since, limit=limit):
        if category is not None and view.classification.category != category:
            continue
        status: VerificationStatus = ver["status"] if ver else "unverified"
        out.append(to_news_event(view, status, ver["primary_source_url"] if ver else None, as_of))
    return out


def publish_settled_events(
    conn: Conn, now: datetime, settle_after: timedelta = SETTLE_AFTER
) -> int:
    """Publish an immutable NewsEvent contract snapshot once no article joined for
    ``settle_after`` (contract records are append-only, one per event id)."""
    ids = repo.settled_unpublished_events(conn, now - settle_after)
    n = 0
    for view, ver in event_views_as_of_ids(conn, ids, now):
        status: VerificationStatus = ver["status"] if ver else "unverified"
        publish(conn, to_news_event(view, status, ver["primary_source_url"] if ver else None, now))
        repo.mark_event_published(conn, view.event_id, now)
        n += 1
    return n


def event_views_as_of_ids(
    conn: Conn, ids: Sequence[str], as_of: datetime
) -> list[tuple[EventView, dict[str, Any] | None]]:
    if not ids:
        return []
    calendar = repo.calendar_refs(conn, as_of)
    members = repo.load_event_articles(conn, ids, as_of)
    verifications = repo.latest_verifications(conn, ids, as_of)
    out = []
    for event_id in ids:
        view = build_event_view(event_id, members.get(event_id, []), calendar, as_of)
        if view is not None:
            out.append((view, verifications.get(event_id)))
    return out


# ============================================================================ event studies
def create_event_study_request(
    conn: Conn,
    *,
    event_id: str,
    instrument: dict[str, str],
    timeframe: str,
    pre_window_bars: int,
    post_window_bars: int,
    metrics: Sequence[str] = DEFAULT_STUDY_METRICS,
    baseline: str = "matched_random_times",
    as_of: datetime | None = None,
    now: datetime,
) -> EventStudyRequest:
    """Create (idempotently) and publish an EventStudyRequest aligned on availability time.

    ``event_id`` may be a NewsEvent id (``nev_...``) or an EconomicCalendarEvent version id
    (``ece_...``). For news events the alignment is computed from what was known at ``as_of``
    (default: now).
    """
    as_of = ensure_utc(as_of or now)
    event_time: datetime
    alignment: Alignment
    if event_id.startswith("ece_"):
        payload = repo.calendar_payload(conn, event_id)
        if payload is None:
            raise KeyError(f"unknown calendar event {event_id}")
        cal = from_payload(EconomicCalendarEvent, payload)
        if cal.known_at > as_of:
            raise ValueError(f"calendar event {event_id} was not known at {to_iso_z(as_of)}")
        if cal.release_time is not None:
            event_time, alignment = cal.release_time, "release_time"
        else:
            event_time, alignment = cal.scheduled_time, "scheduled_time"
        kind = "calendar"
        sources = [
            {
                "kind": "contract",
                "ref": f"EconomicCalendarEvent:{event_id}",
                "content_hash": None,
                "retrieved_at": None,
            }
        ]
    else:
        views = event_views_as_of_ids(conn, [event_id], as_of)
        if not views:
            raise KeyError(f"news event {event_id} unknown or not visible at {to_iso_z(as_of)}")
        view = views[0][0]
        event_time, alignment = view.available_at, view.alignment
        kind = "news"
        sources = [
            {
                "kind": "contract",
                "ref": f"NewsEvent:{event_id}",
                "content_hash": None,
                "retrieved_at": None,
            }
        ]
    request = build_event_study_request(
        event_id=event_id,
        event_time=ensure_utc(event_time),
        alignment=alignment,
        instrument=instrument,
        timeframe=timeframe,
        pre_window_bars=pre_window_bars,
        post_window_bars=post_window_bars,
        metrics=metrics,
        baseline=baseline,
        created_at=now,
        source_refs=sources,
    )
    existing = conn.execute(
        "SELECT payload FROM event_studies WHERE request_id=%s", (request.request_id,)
    ).fetchone()
    if existing is not None:
        return from_payload(EventStudyRequest, existing["payload"])
    payload = to_payload(request)
    repo.insert_event_study(conn, payload, kind)
    publish(conn, request)
    return request


def instrument_ref(symbol: str = "BTCUSDT", market_type: str = "spot") -> dict[str, str]:
    if not symbol.endswith("USDT"):
        raise ValueError("only USDT-quoted Binance instruments are supported")
    return {
        "symbol": symbol,
        "base_asset": symbol[: -len("USDT")],
        "quote_asset": "USDT",
        "venue": "binance",
        "market_type": market_type,
    }


__all__ = [
    "CalendarSyncResult",
    "CollectResult",
    "calendar_as_of",
    "calendar_sync",
    "collect",
    "create_event_study_request",
    "events_as_of",
    "ingest_calendar_document",
    "ingest_feed_document",
    "instrument_ref",
    "process_new_articles",
    "publish_settled_events",
    "record_human_verification",
    "refresh_events",
    "reverify_all",
]

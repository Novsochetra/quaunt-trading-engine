"""End-to-end Engine 02 tests against the isolated temp DB, using recorded real fixtures."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import psycopg
import pytest
from pydantic import ValidationError

from quantlab.cli import build_parser, main
from quantlab.common.contract_store import get, latest
from quantlab.common.provenance import provenance
from quantlab.contracts import to_payload
from quantlab.contracts.generated.economic_calendar_event_schema import EconomicCalendarEvent
from quantlab.contracts.generated.event_impact_assessment_schema import EventImpactAssessment
from quantlab.contracts.generated.event_study_request_schema import EventStudyRequest
from quantlab.contracts.generated.news_event_schema import NewsEvent
from quantlab.contracts.generated.source_verification_schema import SourceVerification
from quantlab.news import impact, service
from quantlab.news import repository as repo
from quantlab.news.models import SourceSpec
from tests.news._helpers import RETRIEVED_AT, StepClock, fixture_fetcher

pytestmark = pytest.mark.integration

Conn = psycopg.Connection[Any]
FOMC_STATEMENT = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261209a.htm"
COINTELEGRAPH_COINBASE = (
    "https://cointelegraph.com/news/washington-judge-rules-coinbase-staking-service-not-securities"
)


def _event_of(db: Conn, canonical: str) -> str:
    row = db.execute(
        """SELECT ea.event_id FROM news_event_articles ea JOIN news_articles a USING (article_id)
            WHERE a.canonical_url=%s""",
        (canonical,),
    ).fetchone()
    assert row is not None, canonical
    return str(row["event_id"])


def _count(db: Conn, sql: str, *params: Any) -> int:
    row = db.execute(sql, params).fetchone()
    assert row is not None
    return int(next(iter(row.values())))


@pytest.fixture
def loaded(db: Conn) -> tuple[Conn, service.CollectResult, StepClock]:
    clock = StepClock(RETRIEVED_AT)
    service.calendar_sync(db, fixture_fetcher(), clock=clock)
    res = service.collect(db, fixture_fetcher(), clock=clock)
    return db, res, clock


def test_collect_preserves_urls_and_separates_publication_and_discovery(loaded: Any) -> None:
    db, res, _ = loaded
    ok = {s.source_id for s in res.sources if s.status == "ok"}
    assert {"fed_press_monetary", "cointelegraph", "theblock", "bitcoinops"} <= ok
    assert _count(db, "SELECT count(*) FROM news_articles") == len(res.new_article_ids) == 60
    row = db.execute(
        "SELECT * FROM news_articles WHERE canonical_url=%s", (COINTELEGRAPH_COINBASE,)
    ).fetchone()
    assert row is not None
    assert "utm_source=rss_feed" in row["url"]  # original URL preserved exactly
    assert row["published_at"].isoformat() == "2026-12-11T09:14:53+00:00"
    assert row["published_raw"] == "Fri, 11 Dec 2026 09:14:53 +0000"
    assert row["discovered_at"] > row["published_at"]  # separate clocks
    assert row["discovered_at"] - RETRIEVED_AT < timedelta(seconds=1)
    assert row["publication_status"] == "observed" and len(row["raw_payload_hash"]) == 64
    assert "<title>Washington state judge" in row["raw_payload"]
    # failing sources (no fixture -> 404) are recorded, others still ingested
    failed = db.execute(
        "SELECT result, error FROM ingestion_jobs WHERE job_type='news.collect' AND status='failed'"
    ).fetchall()
    assert failed and all(f["error"] == "http_404" for f in failed)
    src = db.execute(
        "SELECT last_fetch_status FROM news_sources WHERE source_id='theblock'"
    ).fetchone()
    assert src is not None and src["last_fetch_status"] == "ok"


def test_reingestion_is_idempotent(loaded: Any) -> None:
    db, _, clock = loaded
    counts = {
        t: _count(db, f"SELECT count(*) FROM {t}")
        for t in (
            "news_articles",
            "news_events",
            "news_event_articles",
            "event_verifications",
            "contract_records",
        )
    }
    clock.now += timedelta(hours=1)
    again = service.collect(db, fixture_fetcher(), clock=clock)
    assert again.new_article_ids == [] and again.events_created == 0
    assert all(s.new == 0 and s.revised == 0 for s in again.sources)
    for t, n in counts.items():
        assert _count(db, f"SELECT count(*) FROM {t}") == n, t
    # calendar: the second sync learns FOMC release times (new versions); a third is a no-op
    second = service.calendar_sync(db, fixture_fetcher(), clock=clock)
    third = service.calendar_sync(db, fixture_fetcher(), clock=clock)
    assert second.versions_created == second.revisions == 4
    assert third.versions_created == 0 and third.unchanged == 77


def test_identical_canonical_url_is_one_article(loaded: Any) -> None:
    db, res, _ = loaded
    assert (
        _count(db, "SELECT count(*) FROM news_articles WHERE canonical_url=%s", FOMC_STATEMENT) == 1
    )
    fed_all = next(s for s in res.sources if s.source_id == "fed_press_all")
    assert (fed_all.items, fed_all.new, fed_all.duplicates) == (5, 1, 4)


def test_syndicated_reports_grouped_and_corroborated(loaded: Any) -> None:
    db, _, _ = loaded
    event_id = _event_of(db, COINTELEGRAPH_COINBASE)
    members = db.execute(
        """SELECT s.publisher, ea.match_method FROM news_event_articles ea
             JOIN news_articles a USING (article_id) JOIN news_sources s USING (source_id)
            WHERE ea.event_id=%s ORDER BY s.publisher""",
        (event_id,),
    ).fetchall()
    assert [m["publisher"] for m in members] == ["Cointelegraph", "NewsBTC", "The Block"]
    event = db.execute("SELECT * FROM news_events WHERE event_id=%s", (event_id,)).fetchone()
    assert event is not None
    assert event["verification_status"] == "corroborated"
    assert event["category"] == "regulation_legal" and event["scheduled"] is False
    ver = latest(db, SourceVerification, 500)
    mine = [v for v in ver if v.event_id == event_id]
    assert mine and mine[0].independent_source_count == 3 and mine[0].verified_by.type == "system"
    assert mine[0].primary_source_url is None


def test_central_bank_announcement_flow(loaded: Any) -> None:
    """Plan §7 example: official statement located, scheduled, verified, reports grouped."""
    db, _, clock = loaded
    event_id = _event_of(db, FOMC_STATEMENT)
    headlines = [
        r["headline"]
        for r in db.execute(
            """SELECT a.headline FROM news_event_articles ea JOIN news_articles a USING (article_id)
                WHERE ea.event_id=%s ORDER BY a.headline""",
            (event_id,),
        ).fetchall()
    ]
    assert "Fed raises rates by 25 basis points, projects further hikes in 2027" in headlines
    assert "Federal Reserve issues FOMC statement" in headlines
    ev = db.execute("SELECT * FROM news_events WHERE event_id=%s", (event_id,)).fetchone()
    assert ev is not None
    assert ev["scheduled"] is True and ev["category"] == "monetary_policy"
    assert ev["event_type"] == "rate_decision"
    assert ev["verification_status"] == "verified_primary"
    assert ev["primary_source_url"] == FOMC_STATEMENT
    assert ev["canonical_title"] == "Federal Reserve issues FOMC statement"
    assert (
        ev["alignment"] == "scheduled_time"
        and ev["available_at"].isoformat() == "2026-12-09T19:00:00+00:00"
    )
    # Calendar re-sync learns the official release time -> revision + event re-anchored.
    clock.now += timedelta(minutes=5)
    service.calendar_sync(db, fixture_fetcher(), clock=clock)
    versions = db.execute(
        "SELECT event_id, revision_of, release_time, known_at FROM economic_calendar_events WHERE series_key='fomc:2026-12-09' ORDER BY known_at"
    ).fetchall()
    assert len(versions) == 2
    assert versions[1]["revision_of"] == versions[0]["event_id"]
    assert (
        versions[0]["release_time"] is None
        and versions[1]["release_time"].isoformat() == "2026-12-09T19:00:00+00:00"
    )
    ev2 = db.execute(
        "SELECT alignment, calendar_event_id FROM news_events WHERE event_id=%s", (event_id,)
    ).fetchone()
    assert (
        ev2 is not None
        and ev2["alignment"] == "release_time"
        and ev2["calendar_event_id"] == versions[1]["event_id"]
    )
    published = get(db, EconomicCalendarEvent, versions[1]["event_id"])
    assert published is not None and published.revision_of == versions[0]["event_id"]


def test_single_secondary_report_stays_unverified(loaded: Any) -> None:
    db, _, _ = loaded
    events = service.events_as_of(db, RETRIEVED_AT + timedelta(minutes=1), limit=None)
    inflation = [e for e in events if e.canonical_title.startswith("US inflation holds at 3.7%")]
    assert len(inflation) == 1
    assert (
        inflation[0].verification_status == "unverified" and inflation[0].primary_source_url is None
    )
    assert inflation[0].category == "macro_release" and inflation[0].scheduled is False


def test_point_in_time_event_lists(db: Conn) -> None:
    t1 = RETRIEVED_AT
    t2 = RETRIEVED_AT + timedelta(hours=1)
    service.collect(db, fixture_fetcher(), source_ids=["cointelegraph"], clock=StepClock(t1))
    service.collect(db, fixture_fetcher(), source_ids=["theblock", "newsbtc"], clock=StepClock(t2))
    assert service.events_as_of(db, t1 - timedelta(seconds=1)) == []

    def coinbase(as_of: Any) -> NewsEvent:
        return next(
            e
            for e in service.events_as_of(db, as_of)
            if any(a.canonical_url.unicode_string() == COINTELEGRAPH_COINBASE for a in e.articles)
        )

    early = coinbase(t1 + timedelta(minutes=30))
    assert len(early.articles) == 1 and early.verification_status == "unverified"
    late = coinbase(t2 + timedelta(minutes=30))
    assert len(late.articles) == 3 and late.verification_status == "corroborated"
    assert early.event_id == late.event_id
    # an event first discovered after as_of is invisible
    early_titles = {e.canonical_title for e in service.events_as_of(db, t1 + timedelta(minutes=30))}
    assert not any("long liquidations" in t for t in early_titles)
    late_titles = {e.canonical_title for e in service.events_as_of(db, t2 + timedelta(minutes=30))}
    assert any("long liquidations" in t for t in late_titles)
    # every visible event only carries articles discovered by as_of
    for e in service.events_as_of(db, t1 + timedelta(minutes=30)):
        assert all(a.discovered_at <= t1 + timedelta(minutes=30) for a in e.articles)
    # event-study alignment uses only what was known at as_of
    req = service.create_event_study_request(
        db,
        event_id=early.event_id,
        instrument=service.instrument_ref(),
        timeframe="1h",
        pre_window_bars=24,
        post_window_bars=24,
        as_of=t1 + timedelta(minutes=30),
        now=t2,
    )
    assert (
        req.alignment == "published_at"
        and req.event_time.isoformat() == "2026-12-11T09:14:53+00:00"
    )
    req_late = service.create_event_study_request(
        db,
        event_id=early.event_id,
        instrument=service.instrument_ref(),
        timeframe="1h",
        pre_window_bars=24,
        post_window_bars=24,
        as_of=t2 + timedelta(minutes=30),
        now=t2,
    )
    assert req_late.event_time.isoformat() == "2026-12-11T03:06:31+00:00"  # NewsBTC was earlier
    with pytest.raises(KeyError):
        service.create_event_study_request(
            db,
            event_id=early.event_id,
            instrument=service.instrument_ref(),
            timeframe="1h",
            pre_window_bars=24,
            post_window_bars=24,
            as_of=t1 - timedelta(hours=1),
            now=t2,
        )


def test_calendar_as_of_only_shows_known_versions(loaded: Any) -> None:
    db, _, clock = loaded
    assert service.calendar_as_of(db, RETRIEVED_AT - timedelta(seconds=1)) == []
    before = {c.event_id for c in service.calendar_as_of(db, clock.now)}
    clock.now += timedelta(hours=2)
    service.calendar_sync(db, fixture_fetcher(), clock=clock)
    old_view = service.calendar_as_of(db, clock.now - timedelta(hours=1))
    assert {c.event_id for c in old_view} == before
    new_view = {c.event_id: c for c in service.calendar_as_of(db, clock.now + timedelta(seconds=1))}
    assert len(new_view) == len(before) == 77
    revised = [c for c in new_view.values() if c.revision_of is not None]
    assert len(revised) == 4 and all(c.release_time is not None for c in revised)


def test_human_override_is_audited_and_respected(loaded: Any) -> None:
    db, _, clock = loaded
    event_id = _event_of(db, COINTELEGRAPH_COINBASE)
    with pytest.raises(ValueError):
        service.record_human_verification(
            db,
            event_id=event_id,
            status="verified_primary",
            reviewer_id=" ",
            notes=None,
            now=clock(),
        )
    model = service.record_human_verification(
        db,
        event_id=event_id,
        status="verified_primary",
        reviewer_id="analyst_1",
        notes="checked court docket",
        now=clock(),
        primary_source_url="https://dfi.wa.gov/news/press/x",
    )
    assert model.verified_by.type == "human" and model.status == "verified_primary"
    assert get(db, SourceVerification, model.verification_id) is not None
    log = db.execute(
        "SELECT actor_type, actor_id, details FROM audit_logs WHERE action='news.verification.override' AND subject_id=%s",
        (event_id,),
    ).fetchone()
    assert (
        log is not None
        and log["actor_type"] == "human"
        and log["details"]["system_status"] == "corroborated"
    )
    # a system re-run without new evidence does not override the human decision
    assert service.reverify_all(db, clock()) == 0
    ev = db.execute(
        "SELECT verification_status FROM news_events WHERE event_id=%s", (event_id,)
    ).fetchone()
    assert ev is not None and ev["verification_status"] == "verified_primary"


def test_event_study_requests(loaded: Any) -> None:
    db, _, clock = loaded
    event_id = _event_of(db, FOMC_STATEMENT)
    kwargs: dict[str, Any] = {
        "instrument": service.instrument_ref("BTCUSDT", "usdm_perp"),
        "timeframe": "15m",
        "pre_window_bars": 8,
        "post_window_bars": 16,
    }
    req = service.create_event_study_request(db, event_id=event_id, now=clock(), **kwargs)
    assert (
        req.alignment == "scheduled_time"
        and req.event_time.isoformat() == "2026-12-09T19:00:00+00:00"
    )
    assert req.instrument.market_type == "usdm_perp" and "funding_rate" in req.metrics
    again = service.create_event_study_request(db, event_id=event_id, now=clock(), **kwargs)
    assert again.request_id == req.request_id
    assert _count(db, "SELECT count(*) FROM event_studies WHERE event_id=%s", event_id) == 1
    assert get(db, EventStudyRequest, req.request_id) is not None
    # calendar event directly (released version after re-sync uses the release time)
    clock.now += timedelta(minutes=1)
    service.calendar_sync(db, fixture_fetcher(), clock=clock)
    cal = db.execute(
        "SELECT event_id FROM economic_calendar_events WHERE series_key='fomc:2026-12-09' AND release_time IS NOT NULL"
    ).fetchone()
    assert cal is not None
    creq = service.create_event_study_request(db, event_id=cal["event_id"], now=clock(), **kwargs)
    assert creq.alignment == "release_time"
    row = db.execute(
        "SELECT event_kind FROM event_studies WHERE request_id=%s", (creq.request_id,)
    ).fetchone()
    assert row is not None and row["event_kind"] == "calendar"
    with pytest.raises(ValueError):  # not yet known at that time
        service.create_event_study_request(
            db, event_id=cal["event_id"], now=clock(), as_of=RETRIEVED_AT, **kwargs
        )


def test_settled_events_published_once(loaded: Any) -> None:
    db, res, _ = loaded
    assert res.events_published == 0  # just discovered -> not settled
    n_events = _count(db, "SELECT count(*) FROM news_events")
    later = RETRIEVED_AT + timedelta(hours=73)
    assert service.publish_settled_events(db, later) == n_events
    assert service.publish_settled_events(db, later + timedelta(hours=1)) == 0
    stored = get(db, NewsEvent, _event_of(db, FOMC_STATEMENT))
    assert (
        stored is not None and stored.scheduled and stored.verification_status == "verified_primary"
    )
    assert all(a.discovered_at is not None for a in stored.articles)


def _assessment(event_id: str, **over: Any) -> EventImpactAssessment:
    payload: dict[str, Any] = {
        "assessment_id": "eia_synthetic_1",
        "event_id": event_id,
        "is_hypothesis": True,
        "novelty": 0.4,
        "btc_relevance": 0.7,
        "transmission_mechanism": "synthetic: real rates -> risk appetite",
        "direction_hypothesis": "ambiguous",
        "uncertainty": "high",
        "confidence_score": 0.3,
        "confidence_calibrated": False,
        "affected_markets": ["BTC"],
        "ai_output_id": "aio_synthetic_1",
        "review_status": "draft",
        "provenance": provenance("ai.impact_assessment", "1.0.0", created_at=RETRIEVED_AT),
    }
    payload.update(over)
    return EventImpactAssessment.model_validate(payload)


def test_impact_assessments_are_draft_hypotheses_until_human_review(loaded: Any) -> None:
    db, _, clock = loaded
    event_id = _event_of(db, FOMC_STATEMENT)
    with pytest.raises(ValidationError):
        _assessment(event_id, is_hypothesis=False)
    with pytest.raises(ValidationError):
        _assessment(event_id, confidence_calibrated=True)
    with pytest.raises(impact.AssessmentPolicyError):  # AIOutputRecord must exist
        impact.store_impact_assessment(db, _assessment(event_id), clock())
    db.execute(
        """INSERT INTO ai_outputs (output_id, provider, model, task_type, prompt_id, prompt_version,
               status, payload, created_at) VALUES ('aio_synthetic_1', 'synthetic', 'synthetic',
               'event_impact', 'p', 1, 'draft', '{"status": "draft"}'::jsonb, now())"""
    )
    with pytest.raises(impact.AssessmentPolicyError):
        impact.store_impact_assessment(db, _assessment(event_id, review_status="accepted"), clock())
    with pytest.raises(impact.AssessmentPolicyError):
        impact.store_impact_assessment(db, _assessment(event_id, ai_output_id=None), clock())
    aid = impact.store_impact_assessment(db, _assessment(event_id), clock())
    assert impact.store_impact_assessment(db, _assessment(event_id), clock()) == aid  # idempotent
    served = impact.list_impact_assessments(db, event_id)
    assert [a.review_status for a in served] == ["draft"]
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        db.execute(
            "UPDATE event_impact_assessments SET review_status='accepted' WHERE assessment_id=%s",
            (aid,),
        )
    reviewed = impact.review_impact_assessment(
        db,
        assessment_id=aid,
        reviewer_id="analyst_1",
        status="accepted",
        notes="plausible",
        now=clock(),
    )
    assert reviewed.review_status == "accepted" and reviewed.is_hypothesis is True
    assert (
        _count(db, "SELECT count(*) FROM audit_logs WHERE action='news.impact_assessment.review'")
        == 1
    )
    inputs = impact.assessment_inputs(db, event_id, clock())
    assert inputs["scheduled"] is True and inputs["verification_status"] == "verified_primary"
    assert any(s["url"] == FOMC_STATEMENT for s in inputs["sources"])
    to_payload(reviewed)


def test_failed_source_is_isolated(db: Conn) -> None:
    fetch = fixture_fetcher(fail={"https://cointelegraph.com/rss": 403})
    res = service.collect(
        db, fetch, source_ids=["cointelegraph", "theblock"], clock=StepClock(RETRIEVED_AT)
    )
    by_id = {s.source_id: s for s in res.sources}
    assert by_id["cointelegraph"].status == "failed" and by_id["cointelegraph"].error == "http_403"
    assert by_id["theblock"].status == "ok" and by_id["theblock"].new == 6
    src = db.execute(
        "SELECT last_fetch_status FROM news_sources WHERE source_id='cointelegraph'"
    ).fetchone()
    assert src is not None and src["last_fetch_status"] == "http_403"


def test_cli_registers_news_commands(
    database_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = build_parser()
    args = parser.parse_args(
        ["news", "event-study-request", "--event-id", "nev_x", "--timeframe", "4h"]
    )
    assert args.timeframe == "4h" and callable(args.func)
    monkeypatch.setenv("QUANTLAB_DATABASE_URL", database_url)
    assert main(["news", "list-events", "--as-of", "2000-01-01T00:00:00Z"]) == 0
    assert "# events visible as of 2000-01-01T00:00:00Z: 0" in capsys.readouterr().out
    assert main(["news", "list-calendar", "--as-of", "2000-01-01T00:00:00Z"]) == 0


SYNTHETIC_SOURCE = SourceSpec(
    "synthetic_wire",
    "Synthetic Wire (test only)",
    "Synthetic Wire",
    "feed",
    "https://synthetic-wire.example/feed",
    "secondary_news",
)


def _synthetic_feed(title: str) -> bytes:
    return (
        "<rss><channel><title>synthetic</title><item>"
        f"<title>{title}</title><link>https://synthetic-wire.example/a1?utm_source=x</link>"
        "<pubDate>Fri, 11 Dec 2026 08:00:00 +0000</pubDate></item></channel></rss>"
    ).encode()


def test_correction_to_retraction_is_detected_synthetic(db: Conn) -> None:
    repo.sync_sources(db, [SYNTHETIC_SOURCE])
    stats, new_ids, _ = service.ingest_feed_document(
        db,
        SYNTHETIC_SOURCE,
        _synthetic_feed("Synthetic exchange lists synthetic token"),
        RETRIEVED_AT,
    )
    assert stats.new == 1
    service.process_new_articles(db, new_ids, RETRIEVED_AT)
    event_id = _event_of(db, "https://synthetic-wire.example/a1")
    later = RETRIEVED_AT + timedelta(hours=2)
    stats2, new2, revised = service.ingest_feed_document(
        db,
        SYNTHETIC_SOURCE,
        _synthetic_feed("Retracted: Synthetic exchange lists synthetic token"),
        later,
    )
    assert (stats2.new, stats2.revised, new2) == (0, 1, [])
    # the article keeps its first sighting; the correction is a stored revision
    row = db.execute(
        "SELECT headline, discovered_at FROM news_articles WHERE article_id=%s", (revised[0],)
    ).fetchone()
    assert row is not None and row["headline"] == "Synthetic exchange lists synthetic token"
    assert row["discovered_at"] == RETRIEVED_AT
    service.refresh_events(db, [event_id], later)
    ev = db.execute(
        "SELECT verification_status FROM news_events WHERE event_id=%s", (event_id,)
    ).fetchone()
    assert ev is not None and ev["verification_status"] == "retracted"
    # point in time: before the correction was observed the event was simply unverified
    before = [
        e
        for e in service.events_as_of(db, RETRIEVED_AT + timedelta(hours=1))
        if e.event_id == event_id
    ]
    assert before and before[0].verification_status == "unverified"
    # same payload again -> duplicate, nothing new
    stats3, _, _ = service.ingest_feed_document(
        db,
        SYNTHETIC_SOURCE,
        _synthetic_feed("Retracted: Synthetic exchange lists synthetic token"),
        later,
    )
    assert (stats3.new, stats3.revised, stats3.duplicates) == (0, 0, 1)

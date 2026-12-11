"""SQL access for Engine 02 tables (see ``db/migrations/0200_news_events.sql``)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from quantlab.common.hashing import deterministic_id, new_id, sha256_bytes
from quantlab.news.classify import CalendarRef
from quantlab.news.models import ArticleRecord, FeedItem, SourceSpec
from quantlab.news.urls import InvalidUrlError, canonical_url

Conn = psycopg.Connection[Any]


# ----------------------------------------------------------------------------- sources
def sync_sources(conn: Conn, specs: Iterable[SourceSpec]) -> int:
    n = 0
    for s in specs:
        conn.execute(
            """INSERT INTO news_sources (source_id, name, publisher, kind, url, source_type,
                   official_domains, geography, category_hint, enabled, status_note, license_notes)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (source_id) DO UPDATE SET name=EXCLUDED.name,
                   publisher=EXCLUDED.publisher, kind=EXCLUDED.kind, url=EXCLUDED.url,
                   source_type=EXCLUDED.source_type, official_domains=EXCLUDED.official_domains,
                   geography=EXCLUDED.geography, category_hint=EXCLUDED.category_hint,
                   enabled=EXCLUDED.enabled, status_note=EXCLUDED.status_note,
                   license_notes=EXCLUDED.license_notes, updated_at=now()""",
            (
                s.source_id,
                s.name,
                s.publisher,
                s.kind,
                s.url,
                s.source_type,
                Jsonb(list(s.official_domains)),
                Jsonb(list(s.geography)),
                s.category_hint,
                s.enabled,
                s.status_note,
                s.license_notes,
            ),
        )
        n += 1
    return n


def record_fetch_status(conn: Conn, source_id: str, at: datetime, status: str) -> None:
    conn.execute(
        "UPDATE news_sources SET last_fetch_at=%s, last_fetch_status=%s WHERE source_id=%s",
        (at, status, source_id),
    )


def list_sources(conn: Conn) -> list[dict[str, Any]]:
    return conn.execute("SELECT * FROM news_sources ORDER BY kind, source_id").fetchall()


# ----------------------------------------------------------------------------- jobs
def start_job(conn: Conn, job_type: str, params: dict[str, Any], started_at: datetime) -> str:
    job_id = new_id("job")
    conn.execute(
        """INSERT INTO ingestion_jobs (job_id, job_type, params, status, started_at)
           VALUES (%s, %s, %s, 'running', %s)""",
        (job_id, job_type, Jsonb(params), started_at),
    )
    return job_id


def finish_job(
    conn: Conn,
    job_id: str,
    *,
    status: str,
    finished_at: datetime,
    rows: int,
    result: dict[str, Any],
    error: str | None = None,
) -> None:
    conn.execute(
        """UPDATE ingestion_jobs SET status=%s, finished_at=%s, rows_ingested=%s, result=%s,
               error=%s WHERE job_id=%s""",
        (status, finished_at, rows, Jsonb(result), error, job_id),
    )


# ----------------------------------------------------------------------------- articles
def article_id_for(canonical: str) -> str:
    return deterministic_id("art", canonical)


def insert_article(
    conn: Conn, source: SourceSpec, item: FeedItem, discovered_at: datetime, job_id: str | None
) -> tuple[str, str]:
    """Idempotently store a feed item. Returns ``(article_id, outcome)`` where outcome is
    ``new`` | ``duplicate`` (payload already stored) | ``revised`` (same canonical URL, changed
    headline/summary/date) | ``variant`` (same content, different raw markup). Revisions and
    variants are kept in ``news_article_revisions``; the article keeps its first discovery time."""
    canonical = canonical_url(item.url)
    article_id = article_id_for(canonical)
    payload_hash = sha256_bytes(item.raw_payload.encode())
    cited: list[str] = []
    for link in item.links:
        try:
            c = canonical_url(link)
        except InvalidUrlError:
            continue
        if c != canonical and c not in cited:
            cited.append(c)
    row = conn.execute(
        """INSERT INTO news_articles (article_id, source_id, url, canonical_url, guid, headline,
               summary, categories, cited_urls, cited_canonical_urls, published_at, published_raw,
               published_field, published_precision, publication_status, discovered_at,
               raw_payload, raw_payload_hash, ingestion_job_id)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (canonical_url) DO NOTHING RETURNING article_id""",
        (
            article_id,
            source.source_id,
            item.url,
            canonical,
            item.guid,
            item.headline,
            item.summary,
            Jsonb(list(item.categories)),
            Jsonb(list(item.links)),
            Jsonb(cited),
            item.published_at,
            item.published_raw,
            item.published_field,
            item.published_precision,
            "observed" if item.published_at is not None else "unavailable",
            discovered_at,
            item.raw_payload,
            payload_hash,
            job_id,
        ),
    ).fetchone()
    if row is not None:
        outcome = "new"
    else:
        existing = conn.execute(
            """SELECT raw_payload_hash, headline, summary, published_at FROM news_articles
                WHERE article_id=%s""",
            (article_id,),
        ).fetchone()
        assert existing is not None
        if existing["raw_payload_hash"] == payload_hash:
            outcome = "duplicate"
        elif (existing["headline"], existing["summary"], existing["published_at"]) != (
            item.headline,
            item.summary,
            item.published_at,
        ):
            outcome = "revised"  # the source changed headline/summary/date (correction?)
        else:
            outcome = "variant"  # same content, different raw markup (e.g. another feed)
    if outcome != "duplicate":
        inserted = conn.execute(
            """INSERT INTO news_article_revisions (article_id, raw_payload_hash, headline,
                   published_at, raw_payload, observed_at)
               VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING article_id""",
            (
                article_id,
                payload_hash,
                item.headline,
                item.published_at,
                item.raw_payload,
                discovered_at,
            ),
        ).fetchone()
        if outcome in {"revised", "variant"} and inserted is None:
            outcome = "duplicate"  # this payload was already recorded
    return article_id, outcome


_ARTICLE_SELECT = """
SELECT {extra} a.article_id, a.source_id, s.publisher, s.source_type, a.url, a.canonical_url, a.headline,
       a.summary, a.published_at, a.published_precision, a.discovered_at, a.cited_urls,
       s.category_hint, s.geography, s.official_domains,
       COALESCE((SELECT jsonb_agg(r.headline ORDER BY r.observed_at)
                   FROM news_article_revisions r
                  WHERE r.article_id = a.article_id AND r.observed_at <= %(as_of)s
                    AND r.headline <> a.headline), '[]'::jsonb) AS headline_history
  FROM news_articles a JOIN news_sources s USING (source_id)
"""


def _to_article(row: dict[str, Any]) -> ArticleRecord:
    return ArticleRecord(
        article_id=row["article_id"],
        source_id=row["source_id"],
        publisher=row["publisher"],
        source_type=row["source_type"],
        url=row["url"],
        canonical_url=row["canonical_url"],
        headline=row["headline"],
        summary=row["summary"],
        published_at=row["published_at"],
        published_precision=row["published_precision"],
        discovered_at=row["discovered_at"],
        links=tuple(row["cited_urls"]),
        category_hint=row["category_hint"],
        geography_hint=tuple(row["geography"]),
        official_domains=tuple(row["official_domains"]),
        headline_history=tuple(row["headline_history"]),
    )


FAR_FUTURE = datetime.fromisoformat("9999-12-31T00:00:00+00:00")


def load_articles(
    conn: Conn, article_ids: Sequence[str], as_of: datetime = FAR_FUTURE
) -> list[ArticleRecord]:
    rows = conn.execute(
        _ARTICLE_SELECT.format(extra="")
        + " WHERE a.article_id = ANY(%(ids)s) ORDER BY a.discovered_at, a.article_id",
        {"ids": list(article_ids), "as_of": as_of},
    ).fetchall()
    return [_to_article(r) for r in rows]


def load_event_articles(
    conn: Conn, event_ids: Sequence[str], as_of: datetime = FAR_FUTURE
) -> dict[str, list[ArticleRecord]]:
    rows = conn.execute(
        _ARTICLE_SELECT.format(extra="ea.event_id AS member_of,")
        + """ JOIN news_event_articles ea ON ea.article_id = a.article_id
             WHERE ea.event_id = ANY(%(ids)s) AND a.discovered_at <= %(as_of)s
             ORDER BY a.discovered_at, a.article_id""",
        {"ids": list(event_ids), "as_of": as_of},
    ).fetchall()
    out: dict[str, list[ArticleRecord]] = {e: [] for e in event_ids}
    for r in rows:
        out[r["member_of"]].append(_to_article(r))
    return out


def candidate_event_ids(
    conn: Conn, around: datetime, window_days: int, canonical: str, cited: Sequence[str]
) -> list[str]:
    """Events with an article near ``around`` or linked by citation in either direction."""
    rows = conn.execute(
        """SELECT DISTINCT ea.event_id
             FROM news_event_articles ea JOIN news_articles a USING (article_id)
            WHERE COALESCE(a.published_at, a.discovered_at)
                      BETWEEN %(t)s - make_interval(days => %(w)s) AND %(t)s + make_interval(days => %(w)s)
               OR a.discovered_at
                      BETWEEN %(t)s - make_interval(days => %(w)s) AND %(t)s + make_interval(days => %(w)s)
               OR a.cited_canonical_urls ? %(c)s
               OR a.canonical_url = ANY(%(cited)s)""",
        {"t": around, "w": window_days, "c": canonical, "cited": list(cited)},
    ).fetchall()
    return sorted(r["event_id"] for r in rows)


def event_order(conn: Conn, event_ids: Sequence[str]) -> dict[str, tuple[datetime, str]]:
    rows = conn.execute(
        "SELECT event_id, first_discovered_at FROM news_events WHERE event_id = ANY(%s)",
        (list(event_ids),),
    ).fetchall()
    return {r["event_id"]: (r["first_discovered_at"], r["event_id"]) for r in rows}


def article_event(conn: Conn, article_id: str) -> str | None:
    row = conn.execute(
        "SELECT event_id FROM news_event_articles WHERE article_id=%s", (article_id,)
    ).fetchone()
    return None if row is None else str(row["event_id"])


def create_event_stub(conn: Conn, event_id: str, seed: ArticleRecord, now: datetime) -> None:
    conn.execute(
        """INSERT INTO news_events (event_id, canonical_title, category, event_type, scheduled,
               first_discovered_at, available_at, alignment, verification_status, article_count,
               classifier_version, dedup_version, created_at, updated_at)
           VALUES (%s,%s,'other','general_news',false,%s,%s,'discovered_at','unverified',1,'-','-',%s,%s)
           ON CONFLICT (event_id) DO NOTHING""",
        (event_id, seed.headline, seed.discovered_at, seed.discovered_at, now, now),
    )


def link_article(
    conn: Conn,
    *,
    article_id: str,
    event_id: str,
    method: str,
    score: float | None,
    matched_article_id: str | None,
    linked_at: datetime,
) -> None:
    conn.execute(
        """INSERT INTO news_event_articles (article_id, event_id, match_method, match_score,
               matched_article_id, linked_at) VALUES (%s,%s,%s,%s,%s,%s)
           ON CONFLICT (article_id) DO NOTHING""",
        (article_id, event_id, method, score, matched_article_id, linked_at),
    )


def update_event(conn: Conn, values: dict[str, Any], assets: Sequence[str]) -> None:
    conn.execute(
        """UPDATE news_events SET canonical_title=%(canonical_title)s, summary=%(summary)s,
               category=%(category)s, event_type=%(event_type)s, scheduled=%(scheduled)s,
               calendar_event_id=%(calendar_event_id)s, entities=%(entities)s,
               geography=%(geography)s, first_published_at=%(first_published_at)s,
               first_discovered_at=%(first_discovered_at)s, available_at=%(available_at)s,
               alignment=%(alignment)s, verification_status=%(verification_status)s,
               primary_source_url=%(primary_source_url)s, article_count=%(article_count)s,
               classifier_version=%(classifier_version)s, dedup_version=%(dedup_version)s,
               updated_at=%(updated_at)s
           WHERE event_id=%(event_id)s""",
        {**values, "entities": Jsonb(values["entities"]), "geography": Jsonb(values["geography"])},
    )
    conn.execute("DELETE FROM event_assets WHERE event_id=%s", (values["event_id"],))
    for asset in assets:
        conn.execute(
            "INSERT INTO event_assets (event_id, asset) VALUES (%s,%s)", (values["event_id"], asset)
        )


def visible_event_ids(
    conn: Conn, as_of: datetime, since: datetime | None = None, limit: int | None = None
) -> list[str]:
    """Events with at least one article discovered at or before ``as_of`` (most recent first)."""
    rows = conn.execute(
        """SELECT ea.event_id, MIN(a.discovered_at) AS first_seen,
                  MIN(COALESCE(a.published_at, a.discovered_at)) AS first_time
             FROM news_event_articles ea JOIN news_articles a USING (article_id)
            WHERE a.discovered_at <= %(as_of)s
            GROUP BY ea.event_id
           HAVING %(since)s::timestamptz IS NULL OR MIN(COALESCE(a.published_at, a.discovered_at)) >= %(since)s
            ORDER BY first_time DESC, ea.event_id
            LIMIT %(limit)s""",
        {"as_of": as_of, "since": since, "limit": limit},
    ).fetchall()
    return [r["event_id"] for r in rows]


def event_ids_near(conn: Conn, times: Sequence[datetime], window: timedelta) -> list[str]:
    """Events with an article whose source or discovery time is within ``window`` of any time."""
    out: set[str] = set()
    for t in sorted(set(times)):
        rows = conn.execute(
            """SELECT DISTINCT ea.event_id FROM news_event_articles ea JOIN news_articles a
                   USING (article_id)
                WHERE COALESCE(a.published_at, a.discovered_at) BETWEEN %(lo)s AND %(hi)s""",
            {"lo": t - window, "hi": t + window},
        ).fetchall()
        out.update(r["event_id"] for r in rows)
    return sorted(out)


def event_exists(conn: Conn, event_id: str) -> bool:
    return (
        conn.execute("SELECT 1 FROM news_events WHERE event_id=%s", (event_id,)).fetchone()
        is not None
    )


# ----------------------------------------------------------------------------- calendar
def latest_calendar_version(conn: Conn, series_key: str) -> dict[str, Any] | None:
    row: dict[str, Any] | None = conn.execute(
        """SELECT event_id, content_hash, status, actual FROM economic_calendar_events
            WHERE series_key=%s ORDER BY known_at DESC, created_at DESC LIMIT 1""",
        (series_key,),
    ).fetchone()
    return row


def insert_calendar_version(
    conn: Conn,
    *,
    payload: dict[str, Any],
    series_key: str,
    source_id: str,
    release_url: str | None,
    match_terms: Sequence[str],
    known_at: datetime,
    content_hash: str,
) -> None:
    conn.execute(
        """INSERT INTO economic_calendar_events (event_id, series_key, source_id, name, country,
               category, importance, scheduled_time, release_time, actual, consensus, previous,
               unit, consensus_status, actual_status, revision_of, status, source_url,
               release_url, match_terms, known_at, content_hash, payload)
           VALUES (%(event_id)s, %(series_key)s, %(source_id)s, %(name)s, %(country)s,
               %(category)s, %(importance)s, %(scheduled_time)s, %(release_time)s, %(actual)s,
               %(consensus)s, %(previous)s, %(unit)s, %(consensus_status)s, %(actual_status)s,
               %(revision_of)s, %(status)s, %(source_url)s, %(release_url)s, %(match_terms)s,
               %(known_at)s, %(content_hash)s, %(payload)s)""",
        {
            **payload,
            "series_key": series_key,
            "source_id": source_id,
            "release_url": release_url,
            "match_terms": Jsonb(list(match_terms)),
            "known_at": known_at,
            "content_hash": content_hash,
            "payload": Jsonb(payload),
        },
    )


def calendar_refs(conn: Conn, as_of: datetime = FAR_FUTURE) -> list[CalendarRef]:
    rows = conn.execute(
        """SELECT event_id, series_key, name, scheduled_time, release_time, known_at, match_terms,
                  release_url
             FROM economic_calendar_events WHERE known_at <= %s AND status <> 'cancelled'""",
        (as_of,),
    ).fetchall()
    return [
        CalendarRef(
            event_id=r["event_id"],
            series_key=r["series_key"],
            name=r["name"],
            anchor_time=r["release_time"] or r["scheduled_time"],
            known_at=r["known_at"],
            match_terms=tuple(r["match_terms"]),
            anchor_is_release=r["release_time"] is not None,
            release_url=canonical_url(r["release_url"]) if r["release_url"] else None,
        )
        for r in rows
    ]


def calendar_payloads_as_of(
    conn: Conn, as_of: datetime, start: datetime | None = None, end: datetime | None = None
) -> list[dict[str, Any]]:
    """Latest version per series known at ``as_of`` (optionally scheduled in [start, end))."""
    rows = conn.execute(
        """SELECT DISTINCT ON (series_key) payload, scheduled_time
             FROM economic_calendar_events
            WHERE known_at <= %(as_of)s
            ORDER BY series_key, known_at DESC, created_at DESC""",
        {"as_of": as_of},
    ).fetchall()
    out = [
        r
        for r in rows
        if (start is None or r["scheduled_time"] >= start)
        and (end is None or r["scheduled_time"] < end)
    ]
    out.sort(key=lambda r: r["scheduled_time"])
    return [r["payload"] for r in out]


def calendar_payload(conn: Conn, event_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT payload FROM economic_calendar_events WHERE event_id=%s", (event_id,)
    ).fetchone()
    return None if row is None else dict(row["payload"])


def release_time_for_url(conn: Conn, url: str) -> datetime | None:
    """Publication time of an ingested official article with this canonical URL."""
    row = conn.execute(
        "SELECT published_at FROM news_articles WHERE canonical_url=%s", (canonical_url(url),)
    ).fetchone()
    return None if row is None else row["published_at"]


# ----------------------------------------------------------------------------- verification
def latest_verification(
    conn: Conn, event_id: str, as_of: datetime = FAR_FUTURE
) -> dict[str, Any] | None:
    row: dict[str, Any] | None = conn.execute(
        """SELECT * FROM event_verifications WHERE event_id=%s AND checked_at <= %s
            ORDER BY checked_at DESC, created_at DESC LIMIT 1""",
        (event_id, as_of),
    ).fetchone()
    return row


def latest_verifications(
    conn: Conn, event_ids: Sequence[str], as_of: datetime
) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        """SELECT DISTINCT ON (event_id) * FROM event_verifications
            WHERE event_id = ANY(%s) AND checked_at <= %s
            ORDER BY event_id, checked_at DESC, created_at DESC""",
        (list(event_ids), as_of),
    ).fetchall()
    return {r["event_id"]: r for r in rows}


def insert_verification(
    conn: Conn, payload: dict[str, Any], evidence_hash: str, article_count: int
) -> None:
    conn.execute(
        """INSERT INTO event_verifications (verification_id, event_id, status, primary_source_url,
               corroborating_urls, independent_source_count, conflicting_claims, method,
               verified_by_type, verified_by_id, checked_at, notes, evidence_hash, article_count,
               payload)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (verification_id) DO NOTHING""",
        (
            payload["verification_id"],
            payload["event_id"],
            payload["status"],
            payload["primary_source_url"],
            Jsonb(payload["corroborating_urls"]),
            payload["independent_source_count"],
            Jsonb(payload["conflicting_claims"]),
            Jsonb(payload["method"]),
            payload["verified_by"]["type"],
            payload["verified_by"]["id"],
            payload["checked_at"],
            payload["notes"],
            evidence_hash,
            article_count,
            Jsonb(payload),
        ),
    )


# ----------------------------------------------------------------------------- event studies
def insert_event_study(conn: Conn, payload: dict[str, Any], event_kind: str) -> bool:
    row = conn.execute(
        """INSERT INTO event_studies (request_id, event_id, event_kind, symbol, market_type,
               timeframe, event_time, alignment, payload)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (request_id) DO NOTHING
           RETURNING request_id""",
        (
            payload["request_id"],
            payload["event_id"],
            event_kind,
            payload["instrument"]["symbol"],
            payload["instrument"]["market_type"],
            payload["timeframe"],
            payload["event_time"],
            payload["alignment"],
            Jsonb(payload),
        ),
    ).fetchone()
    return row is not None


def settled_unpublished_events(conn: Conn, settled_before: datetime) -> list[str]:
    rows = conn.execute(
        """SELECT e.event_id FROM news_events e
            WHERE e.contract_published_at IS NULL
              AND (SELECT MAX(a.discovered_at) FROM news_event_articles ea
                     JOIN news_articles a USING (article_id) WHERE ea.event_id = e.event_id)
                  <= %s
            ORDER BY e.event_id""",
        (settled_before,),
    ).fetchall()
    return [r["event_id"] for r in rows]


def mark_event_published(conn: Conn, event_id: str, at: datetime) -> None:
    conn.execute(
        "UPDATE news_events SET contract_published_at=%s WHERE event_id=%s", (at, event_id)
    )

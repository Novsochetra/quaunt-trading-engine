-- Engine 02 - News & Event Intelligence.
-- Point-in-time rules: every row that represents knowledge carries the time the SYSTEM learned it
-- (discovered_at / known_at / checked_at / linked_at) separately from source-stated times
-- (published_at / scheduled_time / release_time). Historical queries filter on the former.

CREATE TABLE news_sources (
    source_id        TEXT PRIMARY KEY,
    name             TEXT NOT NULL,
    publisher        TEXT NOT NULL,              -- independent publisher identity (corroboration)
    kind             TEXT NOT NULL CHECK (kind IN ('feed', 'fomc_calendar', 'ecb_calendar', 'bea_schedule')),
    url              TEXT NOT NULL,
    source_type      TEXT NOT NULL CHECK (source_type IN ('primary_official', 'primary_company', 'secondary_news', 'aggregator', 'social')),
    official_domains JSONB NOT NULL DEFAULT '[]'::jsonb,
    geography        JSONB NOT NULL DEFAULT '[]'::jsonb,
    category_hint    TEXT,
    enabled          BOOLEAN NOT NULL,
    status_note      TEXT,
    license_notes    TEXT,
    last_fetch_at    TIMESTAMPTZ,
    last_fetch_status TEXT,                      -- 'ok' | 'http_<code>' | 'error: ...'
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One row per canonical URL. Ingestion is idempotent: the first sighting wins and keeps its
-- discovery time; later different payloads for the same URL go to news_article_revisions.
CREATE TABLE news_articles (
    article_id          TEXT PRIMARY KEY,         -- deterministic from canonical_url
    source_id           TEXT NOT NULL REFERENCES news_sources(source_id),
    url                 TEXT NOT NULL,            -- original URL exactly as published by the source
    canonical_url       TEXT NOT NULL UNIQUE,
    guid                TEXT,
    headline            TEXT NOT NULL,
    summary             TEXT,
    categories          JSONB NOT NULL DEFAULT '[]'::jsonb,   -- source-provided categories
    cited_urls          JSONB NOT NULL DEFAULT '[]'::jsonb,   -- outbound links (original)
    cited_canonical_urls JSONB NOT NULL DEFAULT '[]'::jsonb,
    published_at        TIMESTAMPTZ,              -- source-stated; NULL = unknown
    published_raw       TEXT,
    published_field     TEXT,
    published_precision TEXT CHECK (published_precision IN ('second', 'day')),
    publication_status  TEXT NOT NULL CHECK (publication_status IN ('observed', 'unavailable')),
    discovered_at       TIMESTAMPTZ NOT NULL,     -- when our collector first saw it
    raw_payload         TEXT NOT NULL,            -- the feed item as received
    raw_payload_hash    TEXT NOT NULL CHECK (raw_payload_hash ~ '^[0-9a-f]{64}$'),
    ingestion_job_id    TEXT REFERENCES ingestion_jobs(job_id),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((published_at IS NULL) = (publication_status = 'unavailable'))
);
CREATE INDEX news_articles_discovered ON news_articles (discovered_at);
CREATE INDEX news_articles_published ON news_articles (published_at);
CREATE INDEX news_articles_cited ON news_articles USING GIN (cited_canonical_urls);

-- Every distinct payload observed for an article (corrections, retractions, edits).
CREATE TABLE news_article_revisions (
    article_id       TEXT NOT NULL REFERENCES news_articles(article_id),
    raw_payload_hash TEXT NOT NULL,
    headline         TEXT NOT NULL,
    published_at     TIMESTAMPTZ,
    raw_payload      TEXT NOT NULL,
    observed_at      TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (article_id, raw_payload_hash)
);

CREATE TABLE news_events (
    event_id            TEXT PRIMARY KEY,         -- deterministic from the seed article
    canonical_title     TEXT NOT NULL,
    summary             TEXT,
    category            TEXT NOT NULL,
    event_type          TEXT NOT NULL,
    scheduled           BOOLEAN NOT NULL,
    calendar_event_id   TEXT,                     -- matched EconomicCalendarEvent version
    entities            JSONB NOT NULL DEFAULT '[]'::jsonb,
    geography           JSONB NOT NULL DEFAULT '[]'::jsonb,
    first_published_at  TIMESTAMPTZ,
    first_discovered_at TIMESTAMPTZ NOT NULL,
    available_at        TIMESTAMPTZ NOT NULL,     -- point-in-time alignment anchor
    alignment           TEXT NOT NULL CHECK (alignment IN ('published_at', 'discovered_at', 'scheduled_time', 'release_time')),
    verification_status TEXT NOT NULL CHECK (verification_status IN ('unverified', 'corroborated', 'verified_primary', 'disputed', 'retracted')),
    primary_source_url  TEXT,
    article_count       INTEGER NOT NULL CHECK (article_count >= 1),
    classifier_version  TEXT NOT NULL,
    dedup_version       TEXT NOT NULL,
    contract_published_at TIMESTAMPTZ,            -- settled NewsEvent snapshot published
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX news_events_available ON news_events (available_at);
CREATE INDEX news_events_discovered ON news_events (first_discovered_at);

CREATE TABLE news_event_articles (
    article_id  TEXT PRIMARY KEY REFERENCES news_articles(article_id),  -- an article is in one event
    event_id    TEXT NOT NULL REFERENCES news_events(event_id),
    match_method TEXT NOT NULL,                   -- seed | calendar_anchor | cites_original | ...
    match_score DOUBLE PRECISION,
    matched_article_id TEXT REFERENCES news_articles(article_id),
    linked_at   TIMESTAMPTZ NOT NULL
);
CREATE INDEX news_event_articles_event ON news_event_articles (event_id);

CREATE TABLE event_assets (
    event_id TEXT NOT NULL REFERENCES news_events(event_id),
    asset    TEXT NOT NULL,
    PRIMARY KEY (event_id, asset)
);

-- Point-in-time economic calendar: every change is a NEW row linked by revision_of.
CREATE TABLE economic_calendar_events (
    event_id         TEXT PRIMARY KEY,            -- version id
    series_key       TEXT NOT NULL,               -- stable identity, e.g. 'fomc:2026-12-09'
    source_id        TEXT NOT NULL REFERENCES news_sources(source_id),
    name             TEXT NOT NULL,
    country          TEXT NOT NULL,
    category         TEXT NOT NULL,
    importance       TEXT NOT NULL CHECK (importance IN ('low', 'medium', 'high')),
    scheduled_time   TIMESTAMPTZ NOT NULL,
    release_time     TIMESTAMPTZ,
    actual           DOUBLE PRECISION,
    consensus        DOUBLE PRECISION,
    previous         DOUBLE PRECISION,
    unit             TEXT,
    consensus_status TEXT NOT NULL,
    actual_status    TEXT NOT NULL,
    revision_of      TEXT REFERENCES economic_calendar_events(event_id),
    status           TEXT NOT NULL CHECK (status IN ('scheduled', 'released', 'revised', 'cancelled')),
    source_url       TEXT NOT NULL,
    release_url      TEXT,
    match_terms      JSONB NOT NULL DEFAULT '[]'::jsonb,
    known_at         TIMESTAMPTZ NOT NULL,
    content_hash     TEXT NOT NULL,
    payload          JSONB NOT NULL,              -- EconomicCalendarEvent contract
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (consensus IS NOT NULL OR consensus_status = 'unavailable'),
    CHECK (actual IS NOT NULL OR actual_status = 'unavailable')
);
CREATE INDEX economic_calendar_series ON economic_calendar_events (series_key, known_at DESC);
CREATE INDEX economic_calendar_scheduled ON economic_calendar_events (scheduled_time);
CREATE TRIGGER economic_calendar_events_append_only BEFORE UPDATE OR DELETE ON economic_calendar_events
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

-- Append-only verification history (system rules or human overrides; never AI).
CREATE TABLE event_verifications (
    verification_id   TEXT PRIMARY KEY,
    event_id          TEXT NOT NULL REFERENCES news_events(event_id),
    status            TEXT NOT NULL CHECK (status IN ('unverified', 'corroborated', 'verified_primary', 'disputed', 'retracted')),
    primary_source_url TEXT,
    corroborating_urls JSONB NOT NULL DEFAULT '[]'::jsonb,
    independent_source_count INTEGER NOT NULL CHECK (independent_source_count >= 0),
    conflicting_claims JSONB NOT NULL DEFAULT '[]'::jsonb,
    method            JSONB NOT NULL DEFAULT '[]'::jsonb,
    verified_by_type  TEXT NOT NULL CHECK (verified_by_type IN ('human', 'system')),
    verified_by_id    TEXT NOT NULL,
    checked_at        TIMESTAMPTZ NOT NULL,
    notes             TEXT,
    evidence_hash     TEXT NOT NULL,
    article_count     INTEGER NOT NULL,
    payload           JSONB NOT NULL,             -- SourceVerification contract
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX event_verifications_event ON event_verifications (event_id, checked_at DESC);
CREATE TRIGGER event_verifications_append_only BEFORE UPDATE OR DELETE ON event_verifications
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

-- AI-assisted impact assessments (produced by the AI layer, stored/served here). Always
-- hypotheses, never calibrated, and AI records start as 'draft' until a human reviews them.
CREATE TABLE event_impact_assessments (
    assessment_id   TEXT PRIMARY KEY,
    event_id        TEXT NOT NULL REFERENCES news_events(event_id),
    is_hypothesis   BOOLEAN NOT NULL CHECK (is_hypothesis),
    confidence_calibrated BOOLEAN NOT NULL CHECK (NOT confidence_calibrated),
    ai_output_id    TEXT REFERENCES ai_outputs(output_id),
    review_status   TEXT NOT NULL CHECK (review_status IN ('draft', 'reviewed', 'accepted', 'rejected')),
    payload         JSONB NOT NULL,               -- EventImpactAssessment contract as submitted
    created_at      TIMESTAMPTZ NOT NULL,
    reviewed_by     TEXT,
    reviewed_at     TIMESTAMPTZ,
    CHECK (review_status = 'draft' OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL))
);
CREATE INDEX event_impact_assessments_event ON event_impact_assessments (event_id);

-- Event-study requests handed to Engine 03 (EventStudyRequest contracts).
CREATE TABLE event_studies (
    request_id   TEXT PRIMARY KEY,
    event_id     TEXT NOT NULL,
    event_kind   TEXT NOT NULL CHECK (event_kind IN ('news', 'calendar')),
    symbol       TEXT NOT NULL,
    market_type  TEXT NOT NULL,
    timeframe    TEXT NOT NULL,
    event_time   TIMESTAMPTZ NOT NULL,
    alignment    TEXT NOT NULL CHECK (alignment IN ('published_at', 'discovered_at', 'scheduled_time', 'release_time')),
    status       TEXT NOT NULL DEFAULT 'requested' CHECK (status IN ('requested', 'running', 'completed', 'failed', 'cancelled')),
    payload      JSONB NOT NULL,                  -- EventStudyRequest contract
    result_ref   TEXT,                            -- set by Engine 03 (e.g. a ResearchFinding id)
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX event_studies_event ON event_studies (event_id);

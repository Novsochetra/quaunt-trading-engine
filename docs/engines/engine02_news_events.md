# Engine 02 - News & Event Intelligence (`quantlab.news`)

Master plan §7 (plus §5.3 point-in-time rules and §5.4 AI rules). The engine collects news from
public feeds and official calendars, groups duplicate reporting into events, verifies events with
deterministic rules, classifies them, and serves point-in-time event lists and event-study requests.

## Responsibility and boundaries

| Does | Does not |
|---|---|
| Collect RSS/RDF/Atom feeds and official calendar pages, store every article with original URL, canonical URL, source metadata, raw payload + hash, publication time and discovery time. | Scrape paywalled sites, log in anywhere, or use unlicensed consensus data. |
| Deduplicate articles into `news_events` with documented, deterministic rules. | Use an LLM for dedup, classification or verification. **An LLM is never the reason a story is verified.** |
| Verify events deterministically (`unverified` / `corroborated` / `verified_primary` / `disputed` / `retracted`); record human overrides with an audit log entry. | Import `quantlab.ai` (enforced by the architecture test). |
| Store/serve `EventImpactAssessment` records produced elsewhere (AI layer, humans) and enforce `is_hypothesis = true` and `draft` until human review. | Generate impact assessments, run event studies (it only emits `EventStudyRequest`). |
| Version economic-calendar entries point-in-time (`known_at`, `revision_of`). | Invent consensus or actual values: they are `unavailable` unless an official source / licensed provider supplies them. |

Imports: `quantlab.common.*`, `quantlab.contracts`, stdlib, `httpx`, `defusedxml`, `psycopg`.

## Module design

| Module | Purpose |
|---|---|
| `models.py` | Literals (source types, categories, verification statuses) and dataclasses (`SourceSpec`, `FeedItem`, `ArticleRecord`). |
| `sources.py` | Source registry (`SOURCES`), official domains per publisher, `is_primary_url`. A new feed = one `SourceSpec`. |
| `fetch.py` | `http_fetcher()` (httpx, generic UA `quantlab-news-collector/0.1`, 20 s timeout, 8 MiB cap, TLS verified). Fetcher is injectable (tests use recorded fixtures). |
| `feeds.py` | Source adapter for RSS 2.0 / RDF / Atom using `defusedxml` (entity expansion and DTD tricks rejected). Strips HTML, resolves relative links, keeps outbound links (citations) and the raw item XML. |
| `timeparse.py` | RFC-822/ISO parsing. A timestamp **without an explicit zone is treated as unknown** (Python's `email.utils` would silently assume UTC). Local midnight = day precision. |
| `urls.py` | `canonical_url` v1: https, lowercase host, no default port/fragment, no trailing slash, tracking params (`utm_*`, `fbclid`, `gclid`, `mc_*`, `ref`, ...) dropped, query sorted. |
| `classify.py` | `news.classify@1`: weighted regex rules -> category + event type, asset/entity/geography extraction, `match_calendar` (scheduled vs unexpected). |
| `dedup.py` | `news.dedup@1`: tokenisation, grouping rules and thresholds (below). |
| `verify.py` | `news.verify@1`: verification rules, evidence hash. |
| `calendar.py` | Calendar adapters (FOMC, ECB monetary-policy meetings, BEA release schedule), `ConsensusProvider` protocol (no implementation shipped), `build_version` (new/unchanged/revision). |
| `pit.py` | `news.pit@1`: article availability, point-in-time event views, `NewsEvent` and `EventStudyRequest` construction. |
| `repository.py` | All SQL (psycopg, `dict_row`). |
| `service.py` | Orchestration: `collect`, `calendar_sync`, `events_as_of`, `record_human_verification`, `create_event_study_request`, `publish_settled_events`. Services never commit; the CLI wraps them in `transaction()`. |
| `impact.py` | `store_impact_assessment`, `review_impact_assessment`, `get/list`, `assessment_inputs` (deterministic inputs for the AI layer). |
| `cli.py` | `quantlab news ...` commands. |

## Data flow

```
feeds / calendar pages --fetch--> parse (defusedxml) --> news_articles (+revisions, raw hash)
                                                     \-> economic_calendar_events (versions)
news_articles --features--> dedup match vs candidate events (4-day window / citations)
             --> news_events + news_event_articles (match method + score)
             --> classify (+ calendar match) --> event_assets
             --> verify --> event_verifications (append-only, only when evidence changes)
events older than 72h (settled) --> NewsEvent contract (contract_store.publish, once)
event views as_of T --> list-events / EventStudyRequest (contract) --> event_studies
EventImpactAssessment (from AI layer / humans) --> event_impact_assessments (draft) --> human review
```

Each source runs inside its own SAVEPOINT: one failing source (HTTP error, parse error) is
recorded in `news_sources.last_fetch_status` and `ingestion_jobs` and does not affect the others.

## Point-in-time rules

- **System knowledge times** decide visibility: `news_articles.discovered_at` (when we fetched it),
  `economic_calendar_events.known_at`, `event_verifications.checked_at`.
- **Source times** are kept separately: `published_at` (+ raw string, field and precision),
  `scheduled_time`, `release_time`. A publication time is never trusted to be earlier than discovery
  for visibility purposes.
- Article `available_at` = `published_at` if `published_at <= discovered_at`; day-precision dates
  are available at the end of that day (capped by discovery); unknown publication -> `discovered_at`.
- `list-events --as-of T` shows only events with at least one article discovered `<= T`; the
  headline, category, verification status and calendar match are recomputed from articles,
  verifications and calendar versions known at `T` (later corrections are invisible).
- Event-study alignment: scheduled events align on the official release time (`alignment =
  release_time` or `scheduled_time`) from the calendar version known at `as_of`; unscheduled events
  align on the earliest availability of their articles (`alignment = first_available`).
- Calendar entries are versioned. A changed time/status/actual creates a new row with
  `revision_of`; `known_at` is the fetch time. Rows are append-only (DB trigger).

## Deduplication (`news.dedup@1`)

Rules are tried in priority order; the first that matches a candidate event wins, ties broken by
score then earliest event. Tokens: lowercase words minus stopwords; "specific" tokens additionally
exclude institutional boilerplate (e.g. "federal", "reserve", "announces", "minutes"), month names
and years.

| Rule (`match_method`) | Condition | Window |
|---|---|---|
| `canonical_url` | Same canonical URL -> same article row (no new article). | any |
| `calendar_anchor` | Both articles match the same calendar series/anchor. | calendar window |
| `cites_original` | Article links to a **primary** article of the event from a different publisher and shares >= 1 specific token. | 7 days |
| `headline_near_duplicate` | Jaccard >= 0.5, or overlap coefficient >= 0.8 with >= 4 shared tokens. Same publisher needs Jaccard >= 0.9. | 72 h |
| `headline_similar` | Different publishers, Jaccard >= 0.25 and >= 3 shared specific tokens. | 24 h |
| `entity_time` | >= 2 shared entities, token Jaccard >= 0.15, same category. | 24 h |

Thresholds were tuned on the recorded fixtures and the first real run (false merges seen with
lower values: same-publisher interview series, "minutes" releases of different central banks).

## Verification (`news.verify@1`)

Precedence: `retracted` (retraction/withdrawal marker in any article) > `disputed` (>= 2 publishers
and a denial marker opposed by a non-denial report) > `verified_primary` (an article from a
primary source **whose URL host is one of that publisher's official domains**) > `corroborated`
(>= 2 independent publishers) > `unverified`. A secondary article that merely links to an official
URL stays `unverified` (the link is recorded as `official_link_cited` evidence). A new verification
row is written only if the evidence hash changes. Human overrides (`quantlab news verify --status`)
require a reviewer, are stored with `verified_by_type = human` and an audit-log entry
`news.verification.override`; they hold until new articles or a retraction arrive.

## Contracts

| Direction | Contract | Notes |
|---|---|---|
| out | `NewsEvent` | Published once per event after it settles (72 h without new articles); key `event_id`. |
| out | `SourceVerification` | Every system/human verification record. |
| out | `EconomicCalendarEvent` | Every calendar version. |
| out | `EventStudyRequest` | Deterministic `request_id`; idempotent. |
| in/out | `EventImpactAssessment` | Stored and validated (`is_hypothesis = true`, `confidence_calibrated = false`, `draft` on insert, `ai.*` producers must reference an existing `ai_outputs` row). Review state lives in `event_impact_assessments.review_status`. |

No contract schema was changed.

## Database tables (`db/migrations/0200_news_events.sql`)

`news_sources`, `news_articles`, `news_article_revisions`, `news_events`, `news_event_articles`,
`event_assets`, `economic_calendar_events` (append-only), `event_verifications` (append-only),
`event_impact_assessments`, `event_studies`. Collector runs use `ingestion_jobs`
(`news.collect`, `news.calendar_sync`).

## Sources and reachability (probed 2026-12-11 from the dev environment)

Enabled and working (HTTP 200): Federal Reserve (press monetary, press all, speeches), SEC (press
releases, statements), CFTC press, ECB press, Bank of England news, Bank of Japan what's new, BEA
releases, bitcoincore.org, Bitcoin Optech, Cointelegraph, The Block, Bitcoin Magazine, NewsBTC, BBC
Business; calendars: FOMC calendar page, ECB monetary-policy meeting calendar, BEA news schedule.

| Source | URL | Result | Status |
|---|---|---|---|
| BLS latest releases | bls.gov/feed/bls_latest.rss | HTTP 403 | disabled |
| BLS release schedule | bls.gov/schedule | HTTP 403 | not implemented |
| US Treasury press | home.treasury.gov/news/press-releases/feed | HTTP 404 | disabled |
| IMF news | imf.org/en/News/rss | HTTP 403 | disabled |
| Bitcoin Core GitHub releases | github.com/bitcoin/bitcoin/releases.atom | HTTP 403 (egress policy) | disabled; bitcoincore.org used |
| CoinDesk | coindesk.com/arc/outboundfeeds/rss/ | HTTP 403 | disabled |
| Decrypt | decrypt.co/feed | timeout | disabled |
| SEC litigation releases | sec.gov litigation RSS | HTTP 403 | not added |
| Reuters | public RSS | HTTP 404 | not added |
| Blockworks / Kraken blog / Circle | feeds | 308 / 302 / 404 | not added |
| BEA release-schedule (old URL) | bea.gov/news/release-schedule | HTTP 404 | `bea.gov/news/schedule` used |

Disabled sources stay in the registry with `status_note` so `quantlab news sources` shows why.

## Failure and recovery

- Fetch/parse errors: per-source SAVEPOINT rollback, status recorded, job marked failed for that
  source, run continues. Re-running is safe: ingestion is idempotent (canonical URL unique; same
  payload hash = duplicate; changed headline/summary/date = `revised` with the old version kept in
  `news_article_revisions`).
- Calendar re-sync: unchanged content creates nothing; changes create a revision row and refresh
  events within 2 days of the changed anchors.
- Contract publication is append-only and idempotent; a settled event is published once
  (`contract_published_at`).

## Security and observability

- XML parsed only with `defusedxml`; response size capped; no credentials used; TLS always verified;
  generic User-Agent (no personal data).
- Raw payloads stored with SHA-256 hash for provenance.
- Structured logs per source; `ingestion_jobs` rows per run; `news_sources.last_fetch_at/status`;
  audit log for human verification overrides and impact-assessment reviews.

## CLI

```bash
uv run quantlab db migrate
uv run quantlab news sources
uv run quantlab news calendar-sync                       # FOMC, ECB, BEA
uv run quantlab news collect [--source fed_press_monetary] [--no-publish]
uv run quantlab news list-events --as-of 2026-12-10T00:00:00Z --category monetary_policy [--json]
uv run quantlab news list-calendar --as-of 2026-12-11T12:00:00Z --start 2026-12-01 --end 2027-01-31
uv run quantlab news verify                               # re-run system verification
uv run quantlab news verify --event-id nev_... --status verified_primary --by analyst \
    --notes "checked statement" --primary-url https://www.federalreserve.gov/...
uv run quantlab news event-study-request --event-id nev_... --symbol BTCUSDT --market-type spot \
    --timeframe 1h --pre 24 --post 72 --as-of 2026-12-11T12:00:00Z
```

## Test plan

`python/tests/news/`: `test_parsing.py` (feeds, timestamps, URLs), `test_rules.py` (classification,
calendar matching, dedup, verification, availability, PIT views), `test_calendar.py` (calendar
parsers and versioning), `test_integration.py` (temp DB end-to-end through the service layer and
CLI). Fixtures in `tests/news/fixtures/` are trimmed real responses (provenance in its `README.md`);
synthetic data is generated inside tests named `*_synthetic`. No test needs network.

## Real run on the dev database (2026-12-11)

`calendar-sync`: 77 calendar series (FOMC 56, ECB 17, BEA 4), later 4 revisions (FOMC release
links) -> 81 versions. `collect`: 17/17 enabled feeds OK, 521 articles (all with a publication
time, 136 day-precision), 509 events (9 with > 1 article), 4 scheduled events, 171 event-asset
rows. Verification: 388 `verified_primary`, 115 `unverified`, 6 `corroborated`. Categories:
bitcoin_network 119, regulation_legal 96, other 89, monetary_policy 82, macro_release 57,
crypto_ecosystem 20, hack_exploit 19, cross_market 11, protocol_development 8, institutional_etf 5,
geopolitical 3. Second `collect`: 0 new (all duplicates). One `EventStudyRequest` created for the
FOMC decision of 2026-12-09 (aligned on release time 19:00Z). No `NewsEvent` contracts yet (no event
has settled 72 h).

## Known limitations

- BLS, Treasury, IMF, CoinDesk, Decrypt unreachable from the dev environment (see table).
- Consensus is always `unavailable` (no licensed provider); actual values are not parsed (official
  pages publish them in release documents, not in the schedules) and stay `unavailable`.
- BEA schedule: JavaScript-driven reschedules are not seen; cancellations are not detected
  automatically.
- Calendar history: versions are known from the first sync, so strict PIT queries before that
  date treat past releases as unscheduled.
- Calendar times use documented conventions (FOMC 14:00 ET, ECB 14:15 CET) until the release link
  appears.
- Retraction/denial detection is marker-based (regex) and conservative; classification is rule
  based (English only) and puts unmatched items into `other`.

## Acceptance criteria (§7)

| Criterion | Evidence (tests) |
|---|---|
| Original source URLs are preserved | `test_collect_preserves_urls_and_separates_publication_and_discovery`, `test_parse_rss_resolves_relative_links_and_keeps_original_url`, `test_canonical_url`, `test_canonical_url_http_and_https_are_one_identity`, `test_identical_canonical_url_is_one_article` |
| Publication and discovery times are separate | `test_collect_preserves_urls_and_separates_publication_and_discovery`, `test_parse_feed_datetime`, `test_unknown_or_naive_timestamps_stay_unknown`, `test_article_availability_rules` |
| Duplicate reporting is grouped | `test_syndicated_reports_grouped_and_corroborated`, `test_reingestion_is_idempotent`, `test_identical_canonical_url_is_one_article`, `test_syndicated_headlines_are_near_duplicates`, `test_similar_headlines_from_different_publishers`, `test_similar_headlines_from_same_publisher_stay_separate`, `test_time_window_limits_grouping`, `test_entity_time_rule`, `test_calendar_anchor_and_citation_rules`, `test_best_event_prefers_strongest_rule_then_earliest_event` |
| Unverified claims remain explicitly unverified | `test_single_secondary_report_stays_unverified`, `test_single_secondary_source_stays_unverified_even_if_it_cites_official_url`, `test_primary_type_on_foreign_domain_is_not_primary_synthetic`, `test_two_independent_publishers_corroborate_but_one_publisher_twice_does_not`, `test_denial_makes_event_disputed_synthetic`, `test_retraction_wins_synthetic`, `test_correction_to_retraction_is_detected_synthetic`, `test_human_override_is_audited_and_respected` |
| Scheduled and unscheduled events are distinguished | `test_central_bank_announcement_flow`, `test_calendar_match_window_terms_and_point_in_time`, `test_fomc_calendar_parse`, `test_ecb_calendar_parse_decision_days_only`, `test_bea_schedule_parse` |
| AI assessments are traceable and reviewable | `test_impact_assessments_are_draft_hypotheses_until_human_review` (draft only, `is_hypothesis`, `ai_output_id` required for AI producers, human review audited) |
| Historical event studies use only information available at the time | `test_point_in_time_event_lists`, `test_calendar_as_of_only_shows_known_versions`, `test_event_view_only_uses_information_visible_at_as_of`, `test_scheduled_event_aligns_on_calendar_release_time`, `test_event_study_requests`, `test_versioning_new_unchanged_and_revision` |

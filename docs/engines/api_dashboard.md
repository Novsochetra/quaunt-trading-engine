# Read API and dashboard (`ts/api`, package `@quantlab/api`)

Status: implemented. Owner paths: `ts/api/**`, `docs/engines/api_dashboard.md`, `docs/engines/img/api_*.png`.
No migrations were needed (none in the reserved 0900-0999 range).

## 1. Responsibility and boundaries

The API is a **read-only window** onto the lab's PostgreSQL database and kill-switch file, plus a
static dashboard that renders the eight sections of master plan §16.

It does **not** make trading decisions (ADR 0002): there is no endpoint that places, cancels or
modifies orders, creates or approves strategies, edits risk policies, grants trading permissions,
accepts AI output, or disengages the kill switch. The one exception is the emergency stop:

* `POST /risk/kill-switch/engage` creates `<QUANTLAB_DATA_DIR>/KILL_SWITCH` (the file override of
  `quantlab.risk.killswitch`) and appends an `audit_logs` row. Engaging can only make the system
  safer; disengaging remains CLI-only (`quantlab risk kill-switch disengage`, human actor, reason).

Everything else (computations, classifications, validation decisions) is done by the Python engines;
the API serves what they recorded and never computes trading-relevant values. The dashboard only
derives display values (e.g. cumulative PnL of recorded outcomes, a spread in bps from the recorded
best bid/ask) and labels them "derived for display".

## 2. Module design

| Module | Purpose |
|---|---|
| `src/config.ts` | `loadConfig(env)`: env parsing, loopback-only default, `ConfigError` |
| `src/log.ts` | pino options, `redact()` for secrets (keys and values), request/response serializers |
| `src/db.ts` | `createReadDb()` read-only pg pool; `appendAudit()` single INSERT on a short-lived client |
| `src/http.ts` | `ApiError`, JSON error bodies, query schemas, timestamp parsing, keyset cursor encode/decode |
| `src/contracts.ts` | `contract_records` listing/lookup/latest-per-group + `OutboundValidator` (ajv via `@quantlab/contracts`) |
| `src/tables.ts` | generic keyset listing for engine tables with optional payload validation |
| `src/killswitch.ts` | `readKillSwitch()` (same semantics as Python) and `engageFile()` (never overwrites) |
| `src/routes/*.ts` | health, contracts, market, news, research, regimes, strategies (+validation), risk, execution, ai |
| `src/server.ts` | `buildServer(config, deps)`: security headers, error mapping, static allow-list, route wiring |
| `src/main.ts` | entry point (`pnpm --filter @quantlab/api start`), graceful SIGINT/SIGTERM shutdown |
| `public/` | `index.html`, `styles.css` (minimal dark, sharp-edged theme), `js/dom.js` (safe DOM helpers + formatters), `js/charts.js` (hand-rolled SVG), `js/motion.js` (eased transitions, all off under `prefers-reduced-motion`), `js/app.js` (sections, hash routing, keys 1–8 and R = refresh in place, at-a-glance strips on Overview and Execution whose PnL figures are labelled derived for display) |

No frontend framework and no build step: the browser loads plain ES modules served from memory.

## 3. Data flow

```
PostgreSQL (read-only session) ──► Fastify routes ──► outbound ContractValidator ──► JSON ──► dashboard (fetch, DOM text nodes, SVG)
<data_dir>/KILL_SWITCH ──────────► readKillSwitch ──┘
<data_dir>/live/health.json ─────► /health (live collector heartbeat summary)
dashboard "Engage" dialog ──► POST /risk/kill-switch/engage ──► KILL_SWITCH file (+ audit_logs INSERT on a separate connection)
```

## 4. Endpoints

All responses are JSON. Lists return `{items, page: {limit, next_before}}`; pass `next_before` as
`before` for the next (older) page. Unknown query parameters are rejected. Timestamps are ISO-8601
UTC; a timestamp with a time part must carry `Z` or an offset. `limit` is 1..500 (default 50 unless
noted).

| Method / path | Query | Source |
|---|---|---|
| `GET /health` | - | `SELECT 1`, `schema_migrations`, `ingestion_jobs`, `dataset_versions`, `data_quality_reports`, live `health.json`, kill switch. 503 + `status:"down"` when the DB is unreachable; `degraded` with `stale_flags` |
| `GET /contracts` | - | list of known contract types |
| `GET /contracts/:type` | `limit`, `before` | `contract_records`, newest first; unknown type 404 |
| `GET /contracts/:type/:key` | - | one record; 404 for unknown type/key |
| `GET /market/snapshot/latest` | `symbol`, `market_type`, `timeframe` | latest MarketSnapshot / DerivativesSnapshot / OrderBookSnapshot per group |
| `GET /market/snapshots`, `/market/derivatives` | `symbol`, `market_type`, (`timeframe`), `limit`, `before` | snapshot history |
| `GET /market/datasets` | `layer`, `dataset_kind`, `instrument_id`, `all_versions` | `dataset_versions` metadata (no Parquet content) |
| `GET /market/quality` | `instrument_id`, `dataset_kind`, `status`, `limit`, `before` | `data_quality_reports` |
| `GET /news/events` | `as_of`, `verification_status`, `category`, `articles` (0..50), `limit`, `before` | `news_events`, `event_verifications`, `news_articles`, `news_article_revisions` (point in time) |
| `GET /news/calendar` | `from`, `to` (≤400 days), `as_of`, `importance`, `category` | `economic_calendar_events` (latest version known at `as_of`) |
| `GET /research/questions` / `hypotheses` / `experiments` / `findings` | status / conclusion / id filters, `limit`, `before` | Engine 03 tables (rejected and inconclusive findings included) |
| `GET /regimes/latest` | `instrument_id`, `timeframe`, `model_id`, `model_version` | `regime_observations` + MarketRegime contract (fallback: contract records). Engine 04's default model `regime_rules` is always listed first (`default_model_id`, per-item `model_role` = `default` / `alternative`); the dashboard labels other models as alternative research models |
| `GET /regimes/history` | series filters, `model_id`, `from`, `to`, `limit` (≤10000) | observations, transitions, per-label stats; without `model_id` the default model's series is chosen |
| `GET /strategies` | `stage`, `family`, `limit` | latest StrategySpecification per strategy |
| `GET /strategies/:id/versions` | - | versions, candidates, backtest requests/runs, rejections, validation reports, approvals, permissions |
| `GET /strategies/candidates`, `/strategies/backtests` | `strategy_id`, status/purpose filters | contracts / Engine 05 `backtest_runs` |
| `GET /validation/reports` / `approvals` / `permissions` | `strategy_id`, `decision` / `mode` | contract records |
| `GET /risk/policy` | `policy_id` | latest `risk_policies` version per policy |
| `GET /risk/assessments` | `decision`, `limit`, `before` | `risk_assessments` |
| `GET /risk/kill-switch` | - | file + `risk_kill_switch` history |
| `POST /risk/kill-switch/engage` | body `{actor_id, reason, confirm:"ENGAGE"}` | creates file, appends `audit_logs` |
| `GET /execution/positions` / `orders` / `outcomes` / `health` / `quality` / `feedback` | `mode`, `strategy_id`, `limit`, `before` | PositionSnapshot, Order, TradeOutcome, StrategyHealthReport, ExecutionQualityReport, ResearchFeedbackTask contract records |
| `GET /ai/outputs` | `status`, `task_type`, `limit`, `before` | `ai_outputs` |
| `GET /ai/drafts` | `contract_type`, `status` | contract records linked to `ai_outputs` |
| `GET /live` | - | live BTC/USDT spot price (public Binance ticker, cached 4 s, never stored), updater state, last successful candle ingestion |
| `GET /`, `GET /app/*` | - | React dashboard (`ts/dashboard/dist`); the classic dashboard when no build exists |
| `GET /classic`, `GET /static/*` | - | classic dashboard (fixed allow-list, served from memory) |

Errors: `{"error": {"code", "message", "details"?}}` with codes `invalid_params` (400),
`not_found` (404), `unsupported_media_type` (415), `forbidden_origin` (403), `db_unavailable` /
`not_migrated` (503), `engage_failed` / `internal_error` (500).

## 5. Contracts in and out

Inputs: `contract_records` written by the engines and engine tables listed above. Outputs: every
contract payload leaving the API (contract endpoints, embedded payloads in table rows) is validated
against `contracts/schemas` with `ContractValidator`. A failing payload is **withheld**:
`payload: null, validation: {valid: false, errors}` and a warning log line. No schema was changed.

## 6. Configuration

| Variable | Default | Meaning |
|---|---|---|
| `QUANTLAB_DATABASE_URL` | `postgresql://quantlab:quantlab@localhost:5432/quantlab` | database |
| `QUANTLAB_API_HOST` | `127.0.0.1` | bind address; non-loopback refused unless `QUANTLAB_API_ALLOW_REMOTE=true` |
| `QUANTLAB_API_PORT` | `8710` | port |
| `QUANTLAB_DATA_DIR` | `<repo>/data` | kill-switch file and live collector health |
| `QUANTLAB_LOG_LEVEL` | `info` | pino level |
| `QUANTLAB_API_STALE_AFTER_HOURS` | `48` | staleness threshold in `/health` |
| `QUANTLAB_API_STATEMENT_TIMEOUT_MS` | `5000` | per-statement timeout of the read session |
| `QUANTLAB_REPO_ROOT` | auto-detected | locate `contracts/schemas` and `ts/api/public` |
| `QUANTLAB_TEST_DATABASE_URL` | `.../quantlab_test` | admin URL used by tests to create temporary DBs |

## 7. Security model

* Binds to loopback by default; there is **no authentication**, so the actor id on engage is
  self-declared and recorded as such (`human:<actor_id>`, plus remote address in the audit details).
* All reads use a pool whose sessions start with `default_transaction_read_only=on`,
  `statement_timeout` and `TimeZone=UTC`; writes fail with SQLSTATE 25006. Production should
  additionally use a SELECT-only role plus `INSERT` on `audit_logs` for the audit connection.
* Engage hardening: JSON content type required (blocks simple cross-site form posts), `Origin` must
  match `Host`, `confirm:"ENGAGE"`, strict body schema, 4 KiB body limit. The file is created via
  temp file + hard link, so an existing file (e.g. from `touch` or the CLI) is never overwritten.
  If the audit insert fails the file still exists and the response says `audit_logged:false`.
* Dashboard: CSP `default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; …; frame-ancestors 'none'`,
  `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`,
  `Cache-Control: no-store`. All data is inserted as text nodes via `h()`; links only http(s);
  a unit test scans the public files for `innerHTML`, `insertAdjacentHTML`, `eval` and inline handlers.
* Logs: structured JSON, secret keys/values (API keys, tokens, DB passwords) redacted.

## 8. Failure and recovery

* DB unreachable → 503 `db_unavailable`; `/health` 503 `down`; kill-switch status **fails closed**
  (`engaged:true, source:"db_error"`).
* Engine table missing (migration not applied) → 503 `not_migrated`; optional Engine 05 sections in
  `/strategies/:id/versions` return `null`.
* Kill-switch file unreadable (not ENOENT) → treated as present (engaged).
* Stateless process: restart at any time; no caches except the static files.

## 9. Test plan and results

Vitest against a real PostgreSQL: each run creates `quantlab_api_t_<random>`, applies every
`db/migrations/*.sql`, seeds synthetic records (validated against the schemas before insert; all
ids/text prefixed or labelled synthetic) and drops the database afterwards.

Result (2026-12-11): `pnpm --filter @quantlab/api test` → 3 files, 61 tests passed;
`pnpm exec biome check ts/api` clean; `tsc --noEmit` (strict) clean.

## 10. Usage

```bash
pnpm --filter @quantlab/api start            # builds, then listens on http://127.0.0.1:8710
curl -s localhost:8710/health | jq .status
curl -s 'localhost:8710/news/events?as_of=2026-12-01T00:00:00Z&verification_status=verified&limit=10'
curl -s 'localhost:8710/contracts/MarketRegime?limit=2' | jq '.page.next_before'
curl -s -X POST localhost:8710/risk/kill-switch/engage -H 'content-type: application/json' \
  -d '{"actor_id":"alice","reason":"exchange incident","confirm":"ENGAGE"}'
```

## 11. Dashboard

Sections (hash routes): `#overview`, `#market`, `#news`, `#research`, `#regimes`, `#strategies`,
`#risk`, `#execution`. Each card names its source endpoint and shows producer/timestamps (UTC).
Empty states say "No data yet." and which engine/command produces the data; no placeholder numbers.
Charts are SVG with a hover tooltip and a `<details>` table view; palette validated with the dataviz
validator (light and dark), regimes use a two-strip composite encoding (trend + volatility).

Screenshots (dev database, 2026-12-11):

![Overview](img/api_overview.png)
![Market Intelligence](img/api_market.png)
![News Intelligence](img/api_news.png)
![Research Lab](img/api_research.png)
![Market Regimes](img/api_regimes.png)
![Strategy Lab (empty state)](img/api_strategies.png)
![Validation & Risk](img/api_risk.png)
![Execution](img/api_execution.png)

### React dashboard (`ts/dashboard`, package `@quantlab/dashboard`)

The default page at `/` (ADR 0007). The classic page stays at `/classic` as a fallback.

| Folder | Purpose |
|---|---|
| `src/app` | page frame: top bar, navigation, shortcuts |
| `src/live` | "Right now" panel; `liveText.ts` turns live data into plain words |
| `src/data` | fetching, shared 5 s cache, refresh |
| `src/ui` | cards, tables, badges, chart wrapper |
| `src/sections` | the eight sections |

* It reuses `styles.css`, `charts.js` and `dom.js` from `ts/api/public`, so a design change there
  changes both dashboards.
* The page asks `GET /live` every 5 s while it is visible, and reloads its cards after each finished
  update.
* Development with hot reload: start the API, then `pnpm --filter @quantlab/dashboard dev`.

## 12. Known limitations

* Candle history lives in Parquet and is **not** read by the API (no Parquet dependency); the price
  and funding charts use MarketSnapshot / DerivativesSnapshot history and stay empty until those are
  produced at two or more times (schedule `quantlab market snapshot`).
* News `as_of`: visibility, verification status and headlines are point-in-time; event title and
  category are current values.
* No authentication; intended for a single operator on loopback.
* Execution data comes from contract records (no Engine 07 tables existed at time of writing).
* `/ai/drafts` cursor is not unique across contract types with identical timestamps (rare).
* `/regimes/history` returns at most 10 000 observations per request (`truncated` flag).

## 13. Acceptance criteria

| Criterion | Evidence (test) |
|---|---|
| Read routes cannot write | `read-only database access > rejects writes on the read pool` |
| Only write route is engage; no disengage/order/strategy routes | `no write routes besides kill-switch engage` (`it.each`, `registers exactly one non-GET route`), `kill switch engage > has no disengage endpoint` |
| Engage creates file in risk-engine format + audit row | `kill switch engage > creates the KILL_SWITCH file … and appends an audit row`, `never overwrites an existing file but still audits the request` |
| Engage input/origin validation | `kill switch engage` `it.each` invalid bodies, `requires a JSON content type and same-origin requests` |
| Kill switch semantics match Python, fail closed | `latest DB transition decides when no file exists`, `fails closed when the database cannot be read`, `maps unreachable DB to 503 …` |
| Outbound contract validation, pagination, 404s | `contracts > paginates newest first … validates every payload`, `gets a record by key; 404 …` |
| Parameter validation, JSON errors | `parameter validation and errors` (`it.each`), `returns JSON 404 for unknown routes` |
| Point-in-time news / calendar | `news events are point-in-time …`, `calendar returns the version known at as_of` |
| Domain endpoints | `domain endpoints > *` (market, research, regimes, strategies, risk policy, execution, ai) |
| HTML escaping, no HTML sinks | `dashboard escaping helpers (dom.js) > *` |
| Security headers, static allow-list | `serves the dashboard with security headers`, `does not serve files outside the allow-list` |
| Secrets redacted, loopback default | `log redaction > …`, `config > defaults to loopback …` |

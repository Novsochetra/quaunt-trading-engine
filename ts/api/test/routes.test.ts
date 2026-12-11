import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { FastifyInstance } from "fastify";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import type { ApiConfig } from "../src/config.js";
import { buildServer } from "../src/server.js";
import { createTestDb, type TestDb } from "./db.js";
import * as fx from "./fixtures.js";

let tdb: TestDb;
let app: FastifyInstance;
let dataDir: string;
let dashboardDir: string;

const T1 = "2026-01-10T10:00:00Z";
const T2 = "2026-01-11T10:00:00Z";
const T3 = "2026-01-12T10:00:00Z";
const H = "a".repeat(64);

async function seed(rw: TestDb["rw"]) {
  // --- Engine 01 metadata (relative to the real clock so /health staleness is meaningful)
  await rw.query(`INSERT INTO ingestion_jobs (job_id, job_type, status, started_at, finished_at, rows_ingested) VALUES
    ('job_old', 'market.ingest_funding_rates', 'succeeded', now() - interval '10 days', now() - interval '10 days', 5),
    ('job_new', 'market.ingest_candles', 'succeeded', now() - interval '1 hour', now() - interval '59 minutes', 24)`);
  await rw.query(
    `INSERT INTO dataset_versions (dataset_id, dataset_version, dataset_kind, layer, instrument_id, timeframe, time_start,
       time_end, row_count, uri, content_hash, schema_version, source_id) VALUES
     ('candles.synthetic.1h', 1, 'candles', 'normalized', 'binance:spot:BTCUSDT', '1h', now() - interval '2 days',
       now() - interval '1 hour', 47, 'normalized/x/v00001/a.parquet', $1, 'candles/1', 'binance_vision_archive'),
     ('candles.synthetic.1h', 2, 'candles', 'normalized', 'binance:spot:BTCUSDT', '1h', now() - interval '2 days',
       now() - interval '1 hour', 48, 'normalized/x/v00002/a.parquet', $2, 'candles/1', 'binance_vision_archive'),
     ('funding.synthetic', 1, 'funding_rates', 'normalized', 'binance:usdm_perp:BTCUSDT', NULL, now() - interval '30 days',
       now() - interval '10 days', 90, 'normalized/f/v00001/a.parquet', $1, 'funding/1', 'binance_vision_archive')`,
    [H, "b".repeat(64)],
  );
  const dq = fx.qualityReport("dqr_syn_1");
  await rw.query(
    `INSERT INTO data_quality_reports (report_id, instrument_id, dataset_kind, timeframe, status, checked_at, time_start,
       time_end, expected_rows, observed_rows, missing_count, duplicate_count, outlier_count, malformed_count, stale, payload)
     VALUES ('dqr_syn_1', 'binance:spot:BTCUSDT', 'candles', '1h', 'warn', $1, $2, $3, 24, 23, 1, 0, 0, 0, false, $4)`,
    [dq.checked_at, dq.time_range.start, dq.time_range.end, JSON.stringify(dq)],
  );
  await fx.publish(rw, "DataQualityReport", dq);
  await fx.publish(
    rw,
    "MarketSnapshot",
    fx.snapshot("msnap_1", "2026-01-01T10:00:00Z", "100.5"),
    "2026-01-01T10:00:01Z",
  );
  await fx.publish(
    rw,
    "MarketSnapshot",
    fx.snapshot("msnap_2", "2026-01-01T11:00:00Z", "101.25"),
    "2026-01-01T11:00:01Z",
  );

  // --- Engine 02: one event seen at T1 (unverified), verified at T2, second article at T3
  await rw.query(`INSERT INTO news_sources (source_id, name, publisher, kind, url, source_type, enabled)
    VALUES ('syn_feed', 'Synthetic Feed', 'Synthetic', 'feed', 'https://example.org/feed', 'secondary_news', true)`);
  const article = (id: string, headline: string, discovered: string) =>
    rw.query(
      `INSERT INTO news_articles (article_id, source_id, url, canonical_url, headline, published_at, publication_status,
         discovered_at, raw_payload, raw_payload_hash)
       VALUES ($1, 'syn_feed', $2, $2, $3, $4, 'observed', $4, '<item/>', $5)`,
      [id, `https://example.org/${id}`, headline, discovered, H],
    );
  await article("art_1", "Synthetic headline (corrected)", T1);
  await article("art_2", "Second synthetic report", T3);
  await article("art_3", "<script>alert('x')</script> synthetic exploit", T3);
  await rw.query(
    `INSERT INTO news_article_revisions (article_id, raw_payload_hash, headline, raw_payload, observed_at) VALUES
    ('art_1', $1, 'Synthetic headline (original)', '<item/>', $2),
    ('art_1', $3, 'Synthetic headline (corrected)', '<item/>', $4)`,
    [H, T1, "c".repeat(64), "2026-01-11T12:00:00Z"],
  );
  const event = (id: string, title: string, category: string, status: string, discovered: string) =>
    rw.query(
      `INSERT INTO news_events (event_id, canonical_title, category, event_type, scheduled, first_published_at,
         first_discovered_at, available_at, alignment, verification_status, article_count, classifier_version, dedup_version)
       VALUES ($1, $2, $3, 'general', false, $4, $4, $4, 'published_at', $5, 1, 'news.classify@1', 'news.dedup@1')`,
      [id, title, category, discovered, status],
    );
  await event("nev_1", "Synthetic event", "monetary_policy", "verified_primary", T1);
  await event("nev_2", "<script>alert('x')</script> synthetic exploit", "hack_exploit", "unverified", T3);
  await rw.query(
    `INSERT INTO news_event_articles (article_id, event_id, match_method, linked_at) VALUES
    ('art_1', 'nev_1', 'seed', $1), ('art_2', 'nev_1', 'headline_similar', $2), ('art_3', 'nev_2', 'seed', $2)`,
    [T1, T3],
  );
  const verification = (id: string, status: string, at: string) =>
    rw.query(
      `INSERT INTO event_verifications (verification_id, event_id, status, independent_source_count, verified_by_type,
         verified_by_id, checked_at, evidence_hash, article_count, payload)
       VALUES ($1, 'nev_1', $2, 1, 'system', 'news.verify@1', $3, $4, 1, '{}')`,
      [id, status, at, H],
    );
  await verification("ver_1", "unverified", T1);
  await verification("ver_2", "verified_primary", T2);
  const cal = async (e: ReturnType<typeof fx.calendarEvent>) => {
    await rw.query(
      `INSERT INTO economic_calendar_events (event_id, series_key, source_id, name, country, category, importance,
         scheduled_time, consensus_status, actual_status, revision_of, status, source_url, known_at, content_hash, payload)
       VALUES ($1, 'syn:policy', 'syn_feed', $2, 'US', 'monetary_policy', 'high', $3, 'unavailable', 'unavailable', $4, $5, $6, $7, $8, $9)`,
      [e.event_id, e.name, e.scheduled_time, e.revision_of, e.status, e.source_url, e.known_at, H, JSON.stringify(e)],
    );
  };
  await cal(fx.calendarEvent("ece_1", "2026-03-01T19:00:00Z", "2026-01-01T00:00:00Z", null));
  await cal(fx.calendarEvent("ece_2", "2026-03-02T19:00:00Z", "2026-02-01T00:00:00Z", "ece_1"));

  // --- Engine 03 tables
  const q = fx.question("rq_1");
  await rw.query(
    `INSERT INTO research_questions (question_id, title, description, status, priority, origin, review_status, payload)
     VALUES ('rq_1', $1, $2, 'open', 'medium', 'human', 'accepted', $3)`,
    [q.title, q.description, JSON.stringify(q)],
  );
  const hy = fx.hypothesis("hyp_1", "rq_1");
  await rw.query(
    `INSERT INTO hypotheses (hypothesis_id, question_id, statement, stage, status, origin, review_status, expected_direction, payload)
     VALUES ('hyp_1', 'rq_1', $1, 'rejected', 'rejected', 'human', 'accepted', 'two_sided', $2)`,
    [hy.statement, JSON.stringify(hy)],
  );
  const fi = fx.finding("fnd_1", "hyp_1");
  await rw.query(
    `INSERT INTO research_findings (finding_id, hypothesis_id, conclusion, evidence_type, decided_by_type, decided_by_id,
       result_ids, review_status, payload) VALUES ('fnd_1', 'hyp_1', 'rejected', 'correlational', 'rule', 'decision_rule@1',
       '{res_1}', 'accepted', $1)`,
    [JSON.stringify(fi)],
  );

  // --- Engine 04 tables + contracts
  await rw.query(
    `INSERT INTO regime_models (model_id, model_version, model_type, params, params_hash, feature_refs)
    VALUES ('regime_rules', '1.0.0', 'rule_based', '{}', $1, '[]')`,
    [H],
  );
  const labels = [
    ["2026-01-01T01:00:00Z", "bullish_low_vol", "bullish", "low"],
    ["2026-01-01T02:00:00Z", "bullish_low_vol", "bullish", "low"],
    ["2026-01-01T03:00:00Z", "sideways_low_vol", "neutral", "low"],
  ] as const;
  for (const [i, [ts, label, trend, vol]] of labels.entries()) {
    await rw.query(
      `INSERT INTO regime_observations (instrument_id, timeframe, model_id, model_version, feature_timestamp, open_time,
         regime_id, regime_label, raw_label, trend_state, volatility_state, momentum_state, liquidity_state,
         derivatives_status, confidence, confidence_calibrated, in_warmup, features, content_hash, run_id, classified_at)
       VALUES ('binance:spot:BTCUSDT', '1h', 'regime_rules', '1.0.0', $1, $1::timestamptz - interval '1 hour', $2, $3, $3,
         $4, $5, 'neutral', 'healthy', 'unavailable', 0.6, false, false, '{}', $6, 'run_1', $1)`,
      [ts, `rg_${i}`, label, trend, vol, H],
    );
    await fx.publish(rw, "MarketRegime", { ...fx.regime(`rg_${i}`, ts), regime_label: label, trend_state: trend }, ts);
  }
  // An alternative (research) model classified more recently than the default rules model: the
  // API must still list the default model first and label the HMM as an alternative.
  await rw.query(
    `INSERT INTO regime_models (model_id, model_version, model_type, params, params_hash, feature_refs)
    VALUES ('regime_hmm', '1.0.0', 'hmm', '{}', $1, '[]')`,
    [H],
  );
  await rw.query(
    `INSERT INTO regime_observations (instrument_id, timeframe, model_id, model_version, feature_timestamp, open_time,
       regime_id, regime_label, raw_label, trend_state, volatility_state, momentum_state, liquidity_state,
       derivatives_status, confidence, confidence_calibrated, in_warmup, features, content_hash, run_id, classified_at)
     VALUES ('binance:spot:BTCUSDT', '1h', 'regime_hmm', '1.0.0', '2026-01-01T04:00:00Z', '2026-01-01T03:00:00Z',
       'rg_hmm_0', 'bearish_high_vol', 'bearish_high_vol', 'bearish', 'high', 'negative', 'healthy', 'unavailable',
       0.7, false, false, '{}', $1, 'run_hmm', '2026-01-01T04:00:00Z')`,
    [H],
  );
  await rw.query(`INSERT INTO regime_transitions (instrument_id, timeframe, model_id, model_version, transition_time,
      from_label, to_label, previous_started_at, previous_dwell_bars, gap_bars, run_id)
    VALUES ('binance:spot:BTCUSDT', '1h', 'regime_rules', '1.0.0', '2026-01-01T03:00:00Z', 'bullish_low_vol',
      'sideways_low_vol', '2026-01-01T01:00:00Z', 2, 0, 'run_1')`);
  // an invalid payload in the store must never be served
  await fx.publish(
    rw,
    "MarketRegime",
    { regime_id: "rg_bad", schema_version: "1.0.0", bogus: true },
    "2025-12-31T00:00:00Z",
    true,
  );

  // --- Engines 05/06/07 contracts, risk policy, AI output
  await fx.publish(
    rw,
    "StrategySpecification",
    fx.spec("SYN-001", "1.0.0", "research_candidate"),
    "2026-01-01T00:00:00Z",
  );
  await fx.publish(
    rw,
    "StrategySpecification",
    fx.spec("SYN-001", "1.1.0", "out_of_sample_validation"),
    "2026-01-02T00:00:00Z",
  );
  await fx.publish(rw, "StrategyCandidate", fx.candidate("cand_1", "SYN-001", "1.1.0"));
  // Engine 05 tables (0500): registry row, one version and a completed backtest run
  await rw.query(`INSERT INTO strategies (strategy_id, name, family, instrument_id, timeframe, created_by)
    VALUES ('SYN-001', 'Synthetic trend', 'trend_following', 'binance:spot:BTCUSDT', '1h', 'test')`);
  await rw.query(
    `INSERT INTO strategy_versions (strategy_id, version, registered_stage, spec, semantic_hash, code_module,
       code_entrypoint, created_by) VALUES ('SYN-001', '1.0.0', 'research_candidate', $1, $2, 'm', 'e', 'test')`,
    [JSON.stringify(fx.spec("SYN-001", "1.0.0", "research_candidate")), H],
  );
  const btReq = {
    schema_version: "1.0.0",
    request_id: "btreq_1",
    strategy: { strategy_id: "SYN-001", strategy_version: "1.0.0" },
    datasets: [{ dataset_id: "candles.synthetic.1h", dataset_version: 1, content_hash: H, uri: "x" }],
    time_range: { start: "2025-01-01T00:00:00Z", end: "2025-06-01T00:00:00Z" },
    cost_assumptions: {
      taker_fee_bps: 5,
      maker_fee_bps: 2,
      slippage_model: "fixed_bps",
      slippage_bps: 2,
      include_funding: true,
    },
    initial_capital_quote: 10000,
    engine: "event_driven",
    parameter_overrides: [],
    random_seed: 7,
    provenance: fx.prov("engine05.strategy"),
  };
  await rw.query(
    `INSERT INTO backtest_runs (run_id, request_id, strategy_id, version, engine, purpose, status, time_start, time_end,
       request, datasets, params, params_hash, cost_assumptions, initial_capital, random_seed, metrics, trade_count, created_by)
     VALUES ('bt_1', 'btreq_1', 'SYN-001', '1.0.0', 'event_driven', 'exploration', 'completed', '2025-01-01T00:00:00Z',
       '2025-06-01T00:00:00Z', $1, '[]', '{}', $2, $3, 10000, 7, $4, 40, 'test')`,
    [JSON.stringify(btReq), H, JSON.stringify(btReq.cost_assumptions), JSON.stringify(fx.metrics())],
  );
  await fx.publish(rw, "ValidationReport", fx.validationReport("vr_1", "SYN-001", "1.1.0"));
  await fx.publish(rw, "StrategyApproval", fx.approval("appr_1", "SYN-001", "1.1.0"));
  await fx.publish(
    rw,
    "PositionSnapshot",
    fx.position("pos_1", "2026-01-01T01:00:00Z", "0.01"),
    "2026-01-01T01:00:00Z",
  );
  await fx.publish(
    rw,
    "PositionSnapshot",
    fx.position("pos_2", "2026-01-01T02:00:00Z", "0.02"),
    "2026-01-01T02:00:00Z",
  );
  await fx.publish(rw, "OrderRecord", fx.order("ord_1"));
  await fx.publish(rw, "TradeOutcome", fx.outcome("out_1"));
  await fx.publish(rw, "StrategyHealthReport", fx.health("shr_1"));
  await rw.query(
    `INSERT INTO risk_policies (policy_id, version, limits, limits_hash, created_by_type, created_by_id, created_at)
    VALUES ('core', 1, '{"max_leverage": "2"}', $1, 'human', 'alice', '2026-01-01T00:00:00Z'),
           ('core', 2, '{"max_leverage": "1.5"}', $1, 'human', 'alice', '2026-01-02T00:00:00Z')`,
    [H],
  );
  const ai = fx.aiOutput("aio_1");
  await rw.query(
    `INSERT INTO ai_outputs (output_id, provider, model, task_type, prompt_id, prompt_version, status, payload, created_at)
     VALUES ('aio_1', 'anthropic', 'synthetic-model', 'summarize_news', 'news_summary', 1, 'draft', $1, $2)`,
    [JSON.stringify(ai), ai.created_at],
  );
}

beforeAll(async () => {
  tdb = await createTestDb();
  await seed(tdb.rw);
  dataDir = mkdtempSync(join(tmpdir(), "quantlab-api-routes-"));
  const config: ApiConfig = {
    databaseUrl: tdb.url,
    host: "127.0.0.1",
    port: 0,
    dataDir,
    logLevel: "silent",
    staleAfterHours: 48,
    statementTimeoutMs: 5000,
  };
  dashboardDir = mkdtempSync(join(tmpdir(), "quantlab-dashboard-"));
  mkdirSync(join(dashboardDir, "assets"));
  writeFileSync(join(dashboardDir, "index.html"), "<!doctype html><title>synthetic dashboard</title>");
  writeFileSync(join(dashboardDir, "assets", "app.js"), "export {};");
  app = await buildServer(config, {
    logger: false,
    dashboardDir,
    fetchJson: async () => ({ lastPrice: "100.50", priceChangePercent: "-1.5", highPrice: "110", lowPrice: "90" }),
  });
});

afterAll(async () => {
  await app?.close();
  await tdb?.drop();
  rmSync(dataDir, { recursive: true, force: true });
  rmSync(dashboardDir, { recursive: true, force: true });
});

const get = async (url: string) => {
  const res = await app.inject({ method: "GET", url });
  return { status: res.statusCode, body: res.json(), headers: res.headers };
};

describe("health", () => {
  it("reports DB reachability, ingestion and stale datasets", async () => {
    const { status, body } = await get("/health");
    expect(status).toBe(200);
    expect(body.database.reachable).toBe(true);
    expect(body.status).toBe("degraded");
    const jobs = Object.fromEntries(body.ingestion.map((j: { job_type: string }) => [j.job_type, j]));
    expect(jobs["market.ingest_candles"].stale).toBe(false);
    expect(jobs["market.ingest_funding_rates"].stale).toBe(true);
    expect(body.stale_flags).toContain("ingestion_stale:market.ingest_funding_rates");
    expect(body.stale_flags).toContain("dataset_stale:funding.synthetic");
    expect(body.stale_flags).not.toContain("dataset_stale:candles.synthetic.1h");
    expect(body.kill_switch).toMatchObject({ engaged: false, source: "default" });
    expect(body.live_collector).toEqual({ present: false });
  });
});

describe("contracts", () => {
  it("lists contract types", async () => {
    const { body } = await get("/contracts");
    expect(body.types).toContain("MarketRegime");
  });

  it("paginates newest first with an opaque cursor and validates every payload", async () => {
    const p1 = await get("/contracts/MarketRegime?limit=2");
    expect(p1.status).toBe(200);
    expect(p1.body.items.map((r: { record_key: string }) => r.record_key)).toEqual(["rg_2", "rg_1"]);
    expect(p1.body.items.every((r: { validation: { valid: boolean } }) => r.validation.valid)).toBe(true);
    expect(p1.body.page.next_before).toBeTypeOf("string");
    const p2 = await get(`/contracts/MarketRegime?limit=2&before=${p1.body.page.next_before}`);
    expect(p2.body.items.map((r: { record_key: string }) => r.record_key)).toEqual(["rg_0", "rg_bad"]);
    expect(p2.body.page.next_before).toBeNull();
    const bad = p2.body.items[1];
    expect(bad.payload).toBeNull();
    expect(bad.validation.valid).toBe(false);
    expect(bad.validation.errors.length).toBeGreaterThan(0);
  });

  it("gets a record by key; 404 for unknown type or key", async () => {
    const ok = await get("/contracts/StrategySpecification/SYN-001@1.1.0");
    expect(ok.status).toBe(200);
    expect(ok.body.payload.version).toBe("1.1.0");
    expect((await get("/contracts/NotAContract")).status).toBe(404);
    expect((await get("/contracts/NotAContract/x")).body.error.code).toBe("not_found");
    expect((await get("/contracts/MarketRegime/nope")).status).toBe(404);
  });
});

describe("parameter validation and errors", () => {
  it.each([
    "/contracts/MarketRegime?limit=0",
    "/contracts/MarketRegime?limit=501",
    "/contracts/MarketRegime?limit=abc",
    "/contracts/MarketRegime?unknown=1",
    "/contracts/MarketRegime?before=not-a-cursor!",
    "/contracts/MarketRegime?before=Zm9v",
    "/news/events?as_of=2026-01-01T00:00:00",
    "/news/events?as_of=yesterday",
    "/news/events?verification_status=true",
    "/news/calendar?from=2026-02-01&to=2026-01-01",
    "/market/datasets?layer=gold",
    "/regimes/history?timeframe=2h",
  ])("rejects %s with 400 invalid_params", async (url) => {
    const { status, body } = await get(url);
    expect(status).toBe(400);
    expect(body.error.code).toBe("invalid_params");
    expect(body.request_id).toBeTypeOf("string");
  });

  it("returns JSON 404 for unknown routes", async () => {
    const { status, body } = await get("/nope");
    expect(status).toBe(404);
    expect(body.error.code).toBe("not_found");
  });
});

describe("domain endpoints", () => {
  it("market snapshot, datasets, quality", async () => {
    const snap = await get("/market/snapshot/latest");
    expect(snap.body.snapshots).toHaveLength(1);
    expect(snap.body.snapshots[0].payload.snapshot_id).toBe("msnap_2");
    expect(snap.body.derivatives).toEqual([]);
    const hist = await get("/market/snapshots?market_type=spot&timeframe=1h");
    expect(hist.body.items).toHaveLength(2);
    const ds = await get("/market/datasets");
    const candles = ds.body.items.find((d: { dataset_id: string }) => d.dataset_id === "candles.synthetic.1h");
    expect(candles).toMatchObject({ dataset_version: 2, version_count: 2, row_count: 48 });
    const all = await get("/market/datasets?all_versions=true&dataset_kind=candles");
    expect(all.body.items).toHaveLength(2);
    const dq = await get("/market/quality?status=warn");
    expect(dq.body.items[0]).toMatchObject({ report_id: "dqr_syn_1", missing_count: 1, validation: { valid: true } });
    expect(dq.body.items[0].report.checks[0].check).toBe("missing_intervals");
  });

  it("news events are point-in-time (visibility, verification, headline revisions)", async () => {
    const now = await get("/news/events?articles=5");
    expect(now.body.items.map((e: { event_id: string }) => e.event_id)).toEqual(["nev_2", "nev_1"]);
    const e1 = now.body.items[1];
    expect(e1.verification_status).toBe("verified_primary");
    expect(e1.articles.map((a: { headline: string }) => a.headline)).toEqual([
      "Synthetic headline (corrected)",
      "Second synthetic report",
    ]);
    expect(e1.articles[0]).toMatchObject({ source_name: "Synthetic Feed", url: "https://example.org/art_1" });

    const pit = await get("/news/events?as_of=2026-01-10T12:00:00Z");
    expect(pit.body.point_in_time).toBe(true);
    expect(pit.body.items).toHaveLength(1);
    expect(pit.body.items[0].verification_status).toBe("unverified");
    expect(pit.body.items[0].articles.map((a: { headline: string }) => a.headline)).toEqual([
      "Synthetic headline (original)",
    ]);
    expect((await get("/news/events?as_of=2026-01-01")).body.items).toEqual([]);

    const unverified = await get("/news/events?verification_status=unverified");
    expect(unverified.body.items.map((e: { event_id: string }) => e.event_id)).toEqual(["nev_2"]);
    expect(unverified.body.items[0].canonical_title).toContain("<script>"); // served as data; the UI escapes it
    const cat = await get("/news/events?category=monetary_policy&limit=1");
    expect(cat.body.items.map((e: { event_id: string }) => e.event_id)).toEqual(["nev_1"]);
  });

  it("calendar returns the version known at as_of", async () => {
    const old = await get("/news/calendar?from=2026-02-25&to=2026-03-10&as_of=2026-01-15T00:00:00Z");
    expect(old.body.items).toHaveLength(1);
    expect(old.body.items[0]).toMatchObject({ event_id: "ece_1", versions_known: 1, validation: { valid: true } });
    const cur = await get("/news/calendar?from=2026-02-25&to=2026-03-10&as_of=2026-02-15T00:00:00Z");
    expect(cur.body.items[0]).toMatchObject({ event_id: "ece_2", versions_known: 2, revision_of: "ece_1" });
  });

  it("research questions, hypotheses, findings (rejected retained)", async () => {
    const q = await get("/research/questions");
    expect(q.body.items[0]).toMatchObject({ question_id: "rq_1", hypothesis_count: 1, validation: { valid: true } });
    const h = await get("/research/hypotheses?status=rejected");
    expect(h.body.items[0].hypothesis_id).toBe("hyp_1");
    const f = await get("/research/findings?conclusion=rejected");
    expect(f.body.items[0]).toMatchObject({ finding_id: "fnd_1", hypothesis_statement: "Synthetic statement" });
    expect(f.body.items[0].contract.summary).toContain("no effect");
    expect((await get("/research/experiments")).body.items).toEqual([]);
  });

  it("regimes latest and history", async () => {
    const latest = await get("/regimes/latest");
    expect(latest.body.source).toBe("regime_observations");
    expect(latest.body.default_model_id).toBe("regime_rules");
    // default model first even though the alternative HMM row is newer
    expect(latest.body.items[0]).toMatchObject({
      regime_id: "rg_2",
      regime_label: "sideways_low_vol",
      model_id: "regime_rules",
      model_role: "default",
    });
    expect(latest.body.items[0].validation.valid).toBe(true);
    expect(latest.body.items[1]).toMatchObject({ model_id: "regime_hmm", model_role: "alternative" });
    expect(latest.body.items[1].contract).toBeNull();
    const hmmOnly = await get("/regimes/latest?model_id=regime_hmm");
    expect(hmmOnly.body.items.map((r: { model_role: string }) => r.model_role)).toEqual(["alternative"]);
    const hist = await get("/regimes/history");
    expect(hist.body.series).toMatchObject({ instrument_id: "binance:spot:BTCUSDT", model_id: "regime_rules" });
    expect(hist.body.observations.map((o: { regime_id: string }) => o.regime_id)).toEqual(["rg_0", "rg_1", "rg_2"]);
    expect(hist.body.transitions).toHaveLength(1);
    expect(hist.body.label_stats).toEqual(
      expect.arrayContaining([expect.objectContaining({ regime_label: "bullish_low_vol", bars: 2 })]),
    );
    const limited = await get("/regimes/history?limit=2");
    expect(limited.body.truncated).toBe(true);
    expect(limited.body.observations).toHaveLength(2);
  });

  it("strategies, versions and validation", async () => {
    const list = await get("/strategies");
    expect(list.body.items).toHaveLength(1);
    expect(list.body.items[0]).toMatchObject({ strategy_id: "SYN-001", version_count: 2, candidate_count: 1 });
    expect(list.body.items[0].latest.payload.version).toBe("1.1.0");
    const v = await get("/strategies/SYN-001/versions");
    expect(v.body.versions).toHaveLength(2);
    expect(v.body.candidates).toHaveLength(1);
    expect(v.body.validation_reports[0].payload.decision).toBe("fail");
    expect(v.body.approvals[0].payload.approver.type).toBe("human");
    expect(v.body.backtest_runs).toEqual([
      expect.objectContaining({ run_id: "bt_1", status: "completed", trade_count: 40 }),
    ]);
    expect(v.body.rejections).toEqual([]);
    const bt = await get("/strategies/backtests?strategy_id=SYN-001&status=completed");
    expect(bt.body.items[0]).toMatchObject({ run_id: "bt_1", metrics: { trade_count: 40 } });
    expect(bt.body.items[0].validation.valid).toBe(true);
    expect((await get("/strategies/NOPE/versions")).status).toBe(404);
    expect((await get("/validation/reports?decision=fail")).body.items).toHaveLength(1);
    expect((await get("/validation/reports?decision=pass")).body.items).toHaveLength(0);
    expect((await get("/validation/approvals?strategy_id=SYN-001")).body.items).toHaveLength(1);
  });

  it("risk policy returns the latest version per policy", async () => {
    const { body } = await get("/risk/policy");
    expect(body.items).toEqual([expect.objectContaining({ policy_id: "core", version: 2, version_count: 2 })]);
  });

  it("execution endpoints read contract records", async () => {
    const pos = await get("/execution/positions?mode=paper");
    expect(pos.body.items).toHaveLength(1);
    expect(pos.body.items[0].payload.snapshot_id).toBe("pos_2");
    expect((await get("/execution/orders?status=filled")).body.items).toHaveLength(1);
    expect((await get("/execution/orders?status=rejected")).body.items).toHaveLength(0);
    expect((await get("/execution/outcomes")).body.items[0].payload.net_pnl_quote).toBe(0.007);
    expect((await get("/execution/health")).body.items[0].payload.status).toBe("watch");
  });

  it("ai outputs by status", async () => {
    expect((await get("/ai/outputs?status=draft")).body.items[0]).toMatchObject({
      output_id: "aio_1",
      validation: { valid: true },
    });
    expect((await get("/ai/outputs?status=accepted")).body.items).toEqual([]);
  });
});

describe("no write routes besides kill-switch engage", () => {
  it.each([
    ["POST", "/risk/kill-switch/disengage"],
    ["DELETE", "/risk/kill-switch"],
    ["PUT", "/risk/kill-switch"],
    ["POST", "/risk/policy"],
    ["POST", "/strategies"],
    ["POST", "/validation/approvals"],
    ["POST", "/execution/orders"],
    ["POST", "/contracts/OrderRecord"],
    ["PATCH", "/ai/outputs"],
  ] as const)("%s %s -> 404", async (method, url) => {
    const res = await app.inject({ method, url, payload: {} });
    expect(res.statusCode).toBe(404);
  });

  it("registers exactly one non-GET route", () => {
    const routes = app.printRoutes({ commonPrefix: false });
    const methods = [...routes.matchAll(/\(([A-Z, ]+)\)/g)].flatMap((m) => (m[1] ?? "").split(", "));
    const writes = methods.filter((m) => !["GET", "HEAD"].includes(m));
    expect(writes).toEqual(["POST"]);
    expect(routes).toContain("engage");
  });
});

describe("live", () => {
  it("combines the live price, the updater state and the last saved data time", async () => {
    const { status, body } = await get("/live");

    expect(status).toBe(200);
    expect(body.price).toMatchObject({ status: "live", price: { price: "100.50", day_change_pct: -1.5 } });
    expect(body.updates.state).toBe("off");
    expect(body.database_ok).toBe(true);
    expect(Date.now() - Date.parse(body.last_data_update_at)).toBeLessThan(2 * 3_600_000);
  });
});

describe("dashboard and static files", () => {
  it("serves the React dashboard and its assets", async () => {
    const page = await app.inject({ method: "GET", url: "/" });
    expect(page.statusCode).toBe(200);
    expect(page.headers["content-security-policy"]).toContain("script-src 'self'");
    expect(page.body).toContain("synthetic dashboard");

    const script = await app.inject({ method: "GET", url: "/app/assets/app.js" });
    expect(script.statusCode).toBe(200);
    expect(script.headers["content-type"]).toContain("text/javascript");
  });

  it("serves the classic dashboard with security headers", async () => {
    const res = await app.inject({ method: "GET", url: "/classic" });
    expect(res.statusCode).toBe(200);
    expect(res.headers["content-type"]).toContain("text/html");
    expect(res.headers["content-security-policy"]).toContain("script-src 'self'");
    expect(res.headers["x-content-type-options"]).toBe("nosniff");
    expect(res.body).toContain("/static/js/app.js");
    const js = await app.inject({ method: "GET", url: "/static/js/app.js" });
    expect(js.statusCode).toBe(200);
    expect(js.headers["content-type"]).toContain("text/javascript");
  });

  it("does not serve files outside the allow-list", async () => {
    for (const url of [
      "/static/../package.json",
      "/static/%2e%2e/package.json",
      "/static/nope.js",
      "/app/%2e%2e/package.json",
    ]) {
      expect((await app.inject({ method: "GET", url })).statusCode).toBe(404);
    }
  });
});

/**
 * SYNTHETIC test records (clearly not market data): every contract built here is validated against
 * the canonical JSON Schema before it is inserted, exactly like quantlab.common.contract_store.
 */
import { createHash } from "node:crypto";
import type {
  AIOutputRecord,
  DataQualityReport,
  EconomicCalendarEvent,
  Hypothesis,
  InstrumentRef,
  MarketRegime,
  MarketSnapshot,
  OrderRecord,
  PerformanceMetrics,
  PositionSnapshot,
  Provenance,
  ResearchFinding,
  ResearchQuestion,
  StrategyApproval,
  StrategyCandidate,
  StrategyHealthReport,
  StrategySpecification,
  TradeOutcome,
  ValidationReport,
} from "@quantlab/contracts";
import { ContractValidator } from "@quantlab/contracts";
import type pg from "pg";

const validator = new ContractValidator();

export const SPOT: InstrumentRef = {
  symbol: "BTCUSDT",
  base_asset: "BTC",
  quote_asset: "USDT",
  venue: "binance",
  market_type: "spot",
};

export const prov = (producer: string, created_at = "2026-01-01T00:00:00Z"): Provenance => ({
  producer,
  producer_version: "1.0.0",
  code_commit: null,
  created_at,
  sources: [],
  notes: "synthetic test record",
});

const COMPOSITE: Record<string, string[]> = {
  FeatureDefinition: ["name", "version"],
  StrategySpecification: ["strategy_id", "version"],
};

export function recordKey(type: string, payload: Record<string, unknown>): string {
  const comp = COMPOSITE[type];
  if (comp) return comp.map((k) => String(payload[k])).join("@");
  for (const [k, v] of Object.entries(payload)) if (k.endsWith("_id") && typeof v === "string") return v;
  throw new Error(`no key for ${type}`);
}

/** Validate and insert a contract record (created_at optional to control ordering). */
export async function publish(
  rw: pg.Client,
  type: string,
  payload: object,
  createdAt?: string,
  skipValidation = false,
) {
  if (!skipValidation) validator.validate(type, payload);
  const p = payload as Record<string, unknown> & { provenance?: { producer?: string } };
  const key = recordKey(type, p);
  const json = JSON.stringify(payload);
  await rw.query(
    `INSERT INTO contract_records (contract_type, record_key, schema_version, producer, payload, payload_hash, created_at)
     VALUES ($1, $2, $3, $4, $5::jsonb, $6, COALESCE($7::timestamptz, now()))`,
    [
      type,
      key,
      String(p.schema_version ?? "1.0.0"),
      p.provenance?.producer ?? "test",
      json,
      createHash("sha256").update(json).digest("hex"),
      createdAt ?? null,
    ],
  );
  return key;
}

export const metrics = (over: Partial<PerformanceMetrics> = {}): PerformanceMetrics => ({
  net_return: 0.1,
  gross_return: 0.12,
  cagr: null,
  profit_factor: 1.3,
  max_drawdown: 0.08,
  sharpe: 1.1,
  sortino: 1.4,
  win_rate: 0.52,
  avg_win: 10,
  avg_loss: -8,
  expectancy: 1,
  exposure: 0.4,
  turnover: 3,
  fees_paid: 5,
  slippage_paid: 2,
  funding_paid: 1,
  trade_count: 40,
  bars: 1000,
  ...over,
});

export const snapshot = (id: string, asOf: string, close: string): MarketSnapshot => ({
  schema_version: "1.0.0",
  snapshot_id: id,
  instrument: SPOT,
  timeframe: "1h",
  as_of: asOf,
  last_candle_open_time: new Date(Date.parse(asOf) - 3_600_000).toISOString().replace(".000Z", "Z"),
  close_price: close,
  metrics: [
    { name: "return_1", value: 0.001, unit: "ratio", status: "derived", feature_ref: "return_1@1", observed_at: asOf },
  ],
  data_quality_status: "ok",
  quality_report_id: null,
  source_datasets: [],
  provenance: prov("engine01.market.snapshot", asOf),
});

export const regime = (id: string, ts: string): MarketRegime => ({
  schema_version: "1.0.0",
  regime_id: id,
  instrument: SPOT,
  timeframe: "1h",
  feature_timestamp: ts,
  classified_at: ts,
  regime_label: "sideways_low_vol",
  trend_state: "neutral",
  volatility_state: "low",
  momentum_state: "neutral",
  liquidity_state: "healthy",
  derivatives_positioning: { funding_rate_zscore: null, open_interest_change_pct: null, status: "unavailable" },
  confidence: 0.6,
  confidence_calibrated: false,
  model: { model_id: "regime_rules", model_version: "1.0.0", model_type: "rule_based" },
  features: [],
  provenance: prov("engine04.regime", ts),
});

export const question = (id: string): ResearchQuestion => ({
  schema_version: "1.0.0",
  question_id: id,
  title: "Synthetic question",
  description: "Does a synthetic condition precede synthetic returns?",
  observation: null,
  status: "open",
  priority: "medium",
  tags: ["synthetic"],
  origin: "human",
  ai_output_id: null,
  review_status: "accepted",
  provenance: prov("engine03.research"),
});

export const hypothesis = (id: string, qid: string): Hypothesis => ({
  schema_version: "1.0.0",
  hypothesis_id: id,
  question_id: qid,
  statement: "Synthetic statement",
  null_hypothesis: "no effect",
  alternative_hypothesis: "some effect",
  variables: [{ name: "x", definition: "synthetic", feature_ref: null }],
  horizons: ["24h"],
  expected_direction: "two_sided",
  falsification_criteria: "p >= 0.05",
  status: "rejected",
  origin: "human",
  ai_output_id: null,
  review_status: "accepted",
  provenance: prov("engine03.research"),
});

export const finding = (id: string, hid: string): ResearchFinding => ({
  schema_version: "1.0.0",
  finding_id: id,
  hypothesis_id: hid,
  experiment_result_ids: ["res_1"],
  conclusion: "rejected",
  summary: "Synthetic: no effect found",
  evidence_type: "correlational",
  limitations: [],
  periods_tested: [{ start: "2024-01-01T00:00:00Z", end: "2025-01-01T00:00:00Z" }],
  regimes_tested: [],
  critique_ids: [],
  decided_by: { type: "rule", id: "decision_rule@1" },
  review_status: "accepted",
  provenance: prov("engine03.research"),
});

export const spec = (id: string, version: string, stage: StrategySpecification["stage"]): StrategySpecification => ({
  schema_version: "1.0.0",
  strategy_id: id,
  version,
  name: "Synthetic trend",
  family: "trend_following",
  stage,
  instrument: SPOT,
  timeframe: "1h",
  context_timeframe: "4h",
  required_data: ["candles"],
  features: [],
  entry_rules: [{ rule_id: "e1", description: "synthetic", expression: "x > 0", side: "long" }],
  exit_rules: [{ rule_id: "x1", description: "synthetic", expression: "x < 0" }],
  stop_loss: { type: "percent", value: 0.02 },
  take_profit: null,
  position_sizing: { method: "fixed_fraction", params: {} },
  max_holding_bars: null,
  cost_assumptions: {
    taker_fee_bps: 5,
    maker_fee_bps: 2,
    slippage_model: "fixed_bps",
    slippage_bps: 2,
    include_funding: true,
  } as StrategySpecification["cost_assumptions"],
  regime_constraints: { allowed_regimes: [], blocked_regimes: [] },
  invalidating_conditions: [],
  parameters: [{ name: "lookback", value: 20, rationale: "synthetic", research_ref: null }],
  code_ref: { module: "quantlab.strategy.synthetic", entrypoint: "signal", code_commit: null },
  research_finding_ids: [],
  parent_version: version === "1.0.0" ? null : "1.0.0",
  change_reason: version === "1.0.0" ? null : "synthetic change",
  provenance: prov("engine05.strategy"),
});

export const candidate = (id: string, sid: string, v: string): StrategyCandidate => ({
  schema_version: "1.0.0",
  candidate_id: id,
  strategy: { strategy_id: sid, strategy_version: v },
  backtest_run_ids: ["bt_1"],
  in_sample_metrics: metrics(),
  parameter_trials: 4,
  requested_stage: "methodology_review",
  rank_score: null,
  notes: null,
  provenance: prov("engine05.strategy"),
});

export const validationReport = (id: string, sid: string, v: string): ValidationReport => ({
  schema_version: "1.0.0",
  report_id: id,
  request_id: "vreq_1",
  strategy: { strategy_id: sid, strategy_version: v },
  target_stage: "out_of_sample_validation",
  decision: "fail",
  gates: [
    {
      gate: "oos_sharpe",
      passed: false,
      metric: "sharpe",
      value: 0.2,
      threshold: 0.5,
      comparator: ">=",
      details: null,
    },
  ],
  in_sample_metrics: metrics(),
  out_of_sample_metrics: metrics({ sharpe: 0.2 }),
  walk_forward_folds: [],
  regime_breakdown: [],
  cost_stress: [],
  parameter_sensitivity: [],
  leakage_checks: [],
  validated_code_commit: null,
  random_seed: 7,
  provenance: prov("engine06.validation"),
});

export const approval = (id: string, sid: string, v: string): StrategyApproval => ({
  schema_version: "1.0.0",
  approval_id: id,
  strategy: { strategy_id: sid, strategy_version: v },
  stage_from: "out_of_sample_validation",
  stage_to: "rejected",
  decision: "rejected",
  validation_report_id: "vr_1",
  approver: { type: "human", id: "reviewer" },
  reason: "synthetic: failed OOS gate",
  decided_at: "2026-01-02T00:00:00Z",
  provenance: prov("engine06.validation"),
});

export const position = (id: string, asOf: string, qty: string): PositionSnapshot => ({
  schema_version: "1.0.0",
  snapshot_id: id,
  mode: "paper",
  instrument: SPOT,
  strategy: { strategy_id: "SYN-001", strategy_version: "1.0.0" },
  quantity: qty,
  avg_entry_price: "100.0",
  mark_price: "101.0",
  unrealized_pnl_quote: 1,
  realized_pnl_quote: 0,
  funding_paid_quote: 0,
  as_of: asOf,
  reconciled: true,
  reconciliation_diff: null,
  provenance: prov("engine07.execution"),
});

export const order = (id: string): OrderRecord => ({
  schema_version: "1.0.0",
  order_id: id,
  client_order_id: `c_${id}`,
  request_id: "ereq_1",
  exchange_order_id: null,
  mode: "paper",
  instrument: SPOT,
  side: "buy",
  order_type: "market",
  quantity: "0.01",
  limit_price: null,
  status: "filled",
  filled_quantity: "0.01",
  avg_fill_price: "100.0",
  fills: [
    {
      fill_id: "f1",
      price: "100.0",
      quantity: "0.01",
      fee: "0.001",
      fee_asset: "USDT",
      liquidity: "taker",
      filled_at: "2026-01-01T01:00:00Z",
    },
  ],
  reject_reason: null,
  submitted_at: "2026-01-01T01:00:00Z",
  updated_at: "2026-01-01T01:00:01Z",
  provenance: prov("engine07.execution"),
});

export const outcome = (id: string): TradeOutcome => ({
  schema_version: "1.0.0",
  outcome_id: id,
  strategy: { strategy_id: "SYN-001", strategy_version: "1.0.0" },
  mode: "paper",
  instrument: SPOT,
  direction: "long",
  entry_time: "2026-01-01T01:00:00Z",
  exit_time: "2026-01-01T05:00:00Z",
  entry_price: "100.0",
  exit_price: "101.0",
  quantity: "0.01",
  gross_pnl_quote: 0.01,
  fees_quote: 0.002,
  slippage_quote: 0.001,
  funding_quote: 0,
  net_pnl_quote: 0.007,
  return_pct: 0.007,
  holding_bars: 4,
  regime_label_at_entry: "sideways_low_vol",
  exit_reason: "signal",
  signal_ids: [],
  order_ids: ["o1"],
  provenance: prov("engine07.execution"),
});

export const health = (id: string): StrategyHealthReport => ({
  schema_version: "1.0.0",
  report_id: id,
  strategy: { strategy_id: "SYN-001", strategy_version: "1.0.0" },
  mode: "paper",
  period: { start: "2026-01-01T00:00:00Z", end: "2026-01-08T00:00:00Z" },
  observed_metrics: metrics(),
  expected_metrics: null,
  status: "watch",
  deviations: [],
  recommended_action: "investigate",
  provenance: prov("engine07.execution"),
});

export const qualityReport = (id: string): DataQualityReport => ({
  schema_version: "1.0.0",
  report_id: id,
  instrument: SPOT,
  dataset_kind: "candles",
  timeframe: "1h",
  time_range: { start: "2026-01-01T00:00:00Z", end: "2026-01-02T00:00:00Z" },
  checked_at: "2026-01-02T00:05:00Z",
  status: "warn",
  checks: [
    {
      check: "missing_intervals",
      status: "warn",
      severity: "warning",
      observed_count: 1,
      details: "synthetic gap",
      examples: [],
    },
  ],
  gaps: [],
  expected_rows: 24,
  observed_rows: 23,
  duplicate_count: 0,
  missing_count: 1,
  outlier_count: 0,
  malformed_count: 0,
  stale: false,
  max_timestamp_drift_ms: null,
  dataset: null,
  provenance: prov("engine01.market.quality"),
});

export const calendarEvent = (
  id: string,
  scheduled: string,
  knownAt: string,
  revisionOf: string | null,
): EconomicCalendarEvent => ({
  schema_version: "1.0.0",
  event_id: id,
  name: "Synthetic policy decision",
  country: "US",
  category: "monetary_policy",
  importance: "high",
  scheduled_time: scheduled,
  release_time: null,
  actual: null,
  consensus: null,
  previous: null,
  unit: null,
  consensus_status: "unavailable",
  actual_status: "unavailable",
  revision_of: revisionOf,
  status: revisionOf ? "revised" : "scheduled",
  source_url: "https://example.org/calendar",
  known_at: knownAt,
  provenance: prov("engine02.news.calendar", knownAt),
});

export const aiOutput = (id: string): AIOutputRecord => ({
  schema_version: "1.0.0",
  output_id: id,
  provider: "anthropic",
  model: "synthetic-model",
  task_type: "summarize_news",
  prompt_id: "news_summary",
  prompt_version: 1,
  input_refs: [],
  output: { text: "synthetic" },
  output_contract: null,
  status: "draft",
  created_at: "2026-01-01T00:00:00Z",
  reviewed_by: null,
  reviewed_at: null,
  review_notes: null,
  token_usage: null,
  provenance: prov("ai.news_analyst"),
});

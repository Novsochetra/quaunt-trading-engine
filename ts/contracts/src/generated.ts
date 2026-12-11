/* eslint-disable */
// GENERATED FILE - DO NOT EDIT. Source: contracts/schemas/*.schema.json
// Regenerate with: pnpm contracts:gen

/**
 * UTC timestamp, ISO-8601, must end in 'Z'.
 *
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "UtcTimestamp".
 */
export type UtcTimestamp = string;
/**
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "SemVer".
 */
export type SemVer = string;
/**
 * Exact decimal encoded as a string (exchange prices/quantities). Never a float.
 *
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "DecimalString".
 */
export type DecimalString = string;
/**
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "Sha256".
 */
export type Sha256 = string;
/**
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "Venue".
 */
export type Venue = "binance";
/**
 * spot = Binance Spot; usdm_perp = Binance USD-M perpetual futures.
 *
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "MarketType".
 */
export type MarketType = "spot" | "usdm_perp";
/**
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "Timeframe".
 */
export type Timeframe = "1m" | "5m" | "15m" | "1h" | "4h" | "1d";
/**
 * How a value was obtained. 'unavailable' values must be null, never silently filled.
 *
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "FieldStatus".
 */
export type FieldStatus = "observed" | "derived" | "estimated" | "delayed" | "unavailable";
/**
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "ReviewStatus".
 */
export type ReviewStatus = "draft" | "reviewed" | "accepted" | "rejected";
/**
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "StrategyStage".
 */
export type StrategyStage =
  | "research_candidate"
  | "exploratory_backtest"
  | "methodology_review"
  | "out_of_sample_validation"
  | "walk_forward_validation"
  | "paper_trading"
  | "human_approval"
  | "controlled_live_eligible"
  | "rejected"
  | "paused"
  | "retired";
/**
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "TradingMode".
 */
export type TradingMode = "backtest" | "paper" | "live";

export interface CommonDefinitions {
  UtcTimestamp?: UtcTimestamp;
  SemVer?: SemVer;
  DecimalString?: DecimalString;
  Sha256?: Sha256;
  Venue?: Venue;
  MarketType?: MarketType;
  Timeframe?: Timeframe;
  InstrumentRef?: InstrumentRef;
  FieldStatus?: FieldStatus;
  SourceRef?: SourceRef;
  Provenance?: Provenance;
  DatasetRef?: DatasetRef;
  TimeRange?: TimeRange;
  ReviewStatus?: ReviewStatus;
  CostAssumptions?: CostAssumptions;
  MetricValue?: MetricValue;
  PerformanceMetrics?: PerformanceMetrics;
  StrategyStage?: StrategyStage;
  TradingMode?: TradingMode;
  Actor?: Actor;
  StrategyRef?: StrategyRef;
}
/**
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "InstrumentRef".
 */
export interface InstrumentRef {
  symbol: string;
  base_asset: string;
  quote_asset: string;
  venue: Venue;
  market_type: MarketType;
}
/**
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "SourceRef".
 */
export interface SourceRef {
  kind: "dataset" | "contract" | "url" | "api_endpoint" | "file" | "experiment_run" | "ai_output" | "other";
  /**
   * Identifier, URL or path of the source.
   */
  ref: string;
  content_hash?: Sha256 | null;
  retrieved_at?: UtcTimestamp | null;
}
/**
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "Provenance".
 */
export interface Provenance {
  /**
   * Component that produced the record, e.g. 'engine01.market.candles'.
   */
  producer: string;
  producer_version: SemVer;
  /**
   * Git commit of the producing code, if known.
   */
  code_commit?: string | null;
  created_at: UtcTimestamp;
  sources: SourceRef[];
  notes?: string | null;
}
/**
 * Immutable reference to a registered dataset version.
 *
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "DatasetRef".
 */
export interface DatasetRef {
  dataset_id: string;
  dataset_version: number;
  content_hash: Sha256;
  uri: string;
}
/**
 * Half-open interval [start, end).
 *
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "TimeRange".
 */
export interface TimeRange {
  start: UtcTimestamp;
  end: UtcTimestamp;
}
/**
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "CostAssumptions".
 */
export interface CostAssumptions {
  taker_fee_bps: number;
  maker_fee_bps: number;
  slippage_model: "fixed_bps" | "volatility_scaled" | "spread_plus_impact";
  /**
   * Base slippage in basis points per side.
   */
  slippage_bps: number;
  /**
   * Funding payments applied to perpetual positions.
   */
  include_funding: boolean;
  notes?: string | null;
}
/**
 * A single measured or derived value. If status is 'unavailable' the value must be null.
 *
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "MetricValue".
 */
export interface MetricValue {
  name: string;
  value: number | null;
  /**
   * Explicit unit, e.g. 'ratio', 'bps', 'usd', 'pct', 'count'.
   */
  unit: string;
  status: FieldStatus;
  /**
   * Feature definition reference 'name@version'.
   */
  feature_ref: string;
  observed_at: UtcTimestamp;
}
/**
 * Standard performance metrics. Returns are fractions (0.05 = 5%). Costs in quote currency.
 *
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "PerformanceMetrics".
 */
export interface PerformanceMetrics {
  net_return: number | null;
  gross_return: number | null;
  cagr: number | null;
  profit_factor: number | null;
  max_drawdown: number | null;
  sharpe: number | null;
  sortino: number | null;
  win_rate: number | null;
  avg_win: number | null;
  avg_loss: number | null;
  expectancy: number | null;
  exposure: number | null;
  turnover: number | null;
  fees_paid: number | null;
  slippage_paid: number | null;
  funding_paid: number | null;
  trade_count: number;
  bars: number;
}
/**
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "Actor".
 */
export interface Actor {
  type: "human" | "system" | "ai";
  id: string;
}
/**
 * This interface was referenced by `CommonDefinitions`'s JSON-Schema
 * via the `definition` "StrategyRef".
 */
export interface StrategyRef {
  strategy_id: string;
  strategy_version: SemVer;
}

/**
 * Every AI (LLM) output is stored with provider, model, prompt version, sources and explicit review status.
 */
export interface AIOutputRecord {
  schema_version: "1.0.0";
  output_id: string;
  provider: string;
  model: string;
  task_type:
    | "summarize_news"
    | "event_impact"
    | "propose_research_question"
    | "propose_hypothesis"
    | "draft_experiment_code"
    | "explain_statistics"
    | "research_critique"
    | "risk_explanation"
    | "market_report"
    | "other";
  prompt_id: string;
  prompt_version: number;
  input_refs: SourceRef[];
  output: {};
  output_contract: string | null;
  status: ReviewStatus;
  created_at: UtcTimestamp;
  reviewed_by: string | null;
  reviewed_at: UtcTimestamp | null;
  review_notes: string | null;
  token_usage: {
    input_tokens: number;
    output_tokens: number;
  } | null;
  provenance: Provenance;
}

/**
 * Engine 05 output. Request to backtest an exact strategy version under explicit assumptions.
 */
export interface BacktestRequest {
  schema_version: "1.0.0";
  request_id: string;
  strategy: StrategyRef;
  /**
   * @minItems 1
   */
  datasets: [DatasetRef, ...DatasetRef[]];
  time_range: TimeRange;
  cost_assumptions: CostAssumptions;
  initial_capital_quote: number;
  engine: "vectorized" | "event_driven";
  parameter_overrides: {
    name: string;
    value: number | string | boolean;
    rationale: string;
    research_ref: string | null;
  }[];
  random_seed: number | null;
  provenance: Provenance;
}

/**
 * Engine 01 output. Result of automated data-quality checks on a dataset or live feed.
 */
export interface DataQualityReport {
  schema_version: "1.0.0";
  report_id: string;
  instrument: InstrumentRef;
  dataset_kind: string;
  timeframe: Timeframe | null;
  time_range: TimeRange;
  checked_at: UtcTimestamp;
  status: "pass" | "warn" | "fail";
  checks: {
    check: string;
    status: "pass" | "warn" | "fail";
    severity: "info" | "warning" | "error" | "critical";
    observed_count: number;
    details: string | null;
    examples: string[];
  }[];
  gaps: TimeRange[];
  expected_rows: number | null;
  observed_rows: number;
  duplicate_count: number;
  missing_count: number;
  outlier_count: number;
  malformed_count: number;
  stale: boolean;
  max_timestamp_drift_ms: number | null;
  dataset: DatasetRef | null;
  provenance: Provenance;
}

/**
 * Engine 01 output. Perpetual-futures positioning data with explicit availability status per field.
 */
export interface DerivativesSnapshot {
  schema_version: "1.0.0";
  snapshot_id: string;
  instrument: InstrumentRef;
  as_of: UtcTimestamp;
  funding_rate: {
    value: number | null;
    funding_time: UtcTimestamp | null;
    status: FieldStatus;
  };
  open_interest: {
    value_base: number | null;
    value_quote: number | null;
    observed_at: UtcTimestamp | null;
    status: FieldStatus;
  };
  mark_price: DecimalString | null;
  index_price: DecimalString | null;
  basis_bps: {
    value: number | null;
    spot_reference_time: UtcTimestamp | null;
    status: FieldStatus;
  };
  liquidations: {
    long_quote: number | null;
    short_quote: number | null;
    window: TimeRange | null;
    status: FieldStatus;
  };
  provenance: Provenance;
}

/**
 * Engine 02 output. Scheduled macro release / central bank event with point-in-time values.
 */
export interface EconomicCalendarEvent {
  schema_version: "1.0.0";
  event_id: string;
  name: string;
  country: string;
  category:
    | "monetary_policy"
    | "macro_release"
    | "institutional_etf"
    | "regulation_legal"
    | "geopolitical"
    | "crypto_ecosystem"
    | "exchange_incident"
    | "hack_exploit"
    | "protocol_development"
    | "bitcoin_network"
    | "cross_market"
    | "other";
  importance: "low" | "medium" | "high";
  scheduled_time: UtcTimestamp;
  release_time: UtcTimestamp | null;
  actual: number | null;
  consensus: number | null;
  previous: number | null;
  unit: string | null;
  consensus_status: FieldStatus;
  actual_status: FieldStatus;
  revision_of: string | null;
  status: "scheduled" | "released" | "revised" | "cancelled";
  source_url: string;
  known_at: UtcTimestamp;
  provenance: Provenance;
}

/**
 * Engine 02 output. AI-assisted assessment. Every field is a HYPOTHESIS for research, not a prediction.
 */
export interface EventImpactAssessment {
  schema_version: "1.0.0";
  assessment_id: string;
  event_id: string;
  is_hypothesis: true;
  novelty: number;
  btc_relevance: number;
  transmission_mechanism: string;
  direction_hypothesis: "bullish" | "bearish" | "ambiguous" | "none";
  uncertainty: "low" | "medium" | "high";
  confidence_score: number;
  /**
   * LLM scores are uncalibrated model scores.
   */
  confidence_calibrated: false;
  affected_markets: string[];
  ai_output_id: string | null;
  review_status: ReviewStatus;
  provenance: Provenance;
}

/**
 * Engine 02 output consumed by Engine 03. Request to measure market behavior around an event using point-in-time alignment.
 */
export interface EventStudyRequest {
  schema_version: "1.0.0";
  request_id: string;
  event_id: string;
  instrument: InstrumentRef;
  timeframe: Timeframe;
  event_time: UtcTimestamp;
  alignment: "published_at" | "discovered_at" | "scheduled_time" | "release_time";
  pre_window_bars: number;
  post_window_bars: number;
  metrics: string[];
  baseline: "unconditional" | "matched_random_times" | "same_hour_of_week";
  provenance: Provenance;
}

/**
 * Engine 07 output. Expected vs observed execution costs.
 */
export interface ExecutionQualityReport {
  schema_version: "1.0.0";
  report_id: string;
  strategy: StrategyRef;
  mode: "paper" | "live";
  period: TimeRange;
  order_count: number;
  fill_rate: number | null;
  avg_slippage_bps: number | null;
  expected_slippage_bps: number | null;
  avg_fee_bps: number | null;
  avg_latency_ms: number | null;
  rejections: number;
  notes: string[];
  provenance: Provenance;
}

/**
 * Engine 07. Intent to place an order, created only from a permitted signal.
 */
export interface ExecutionRequest {
  schema_version: "1.0.0";
  request_id: string;
  signal_id: string;
  strategy: StrategyRef;
  permission_id: string;
  mode: "paper" | "live";
  instrument: InstrumentRef;
  side: "buy" | "sell";
  order_type: "market" | "limit";
  quantity: DecimalString;
  limit_price: DecimalString | null;
  reduce_only: boolean;
  /**
   * Optional (added in 1.0.0, backward compatible): protective stop price (quote per base) the caller attaches to an exposure-increasing order; evaluated by the pre-trade risk guard.
   */
  stop_loss_price?: DecimalString | null;
  idempotency_key: string;
  risk_assessment_id: string | null;
  created_at: UtcTimestamp;
  provenance: Provenance;
}

/**
 * Engine 03 output. Fully reproducible specification of an experiment.
 */
export interface ExperimentDefinition {
  schema_version: "1.0.0";
  experiment_id: string;
  hypothesis_id: string;
  method:
    | "conditional_forward_returns"
    | "event_study"
    | "regression"
    | "correlation"
    | "classification_baseline"
    | "regime_conditional"
    | "other";
  /**
   * @minItems 1
   */
  datasets: [DatasetRef, ...DatasetRef[]];
  instrument: InstrumentRef;
  timeframe: Timeframe;
  time_range: TimeRange;
  feature_refs: string[];
  /**
   * Deterministic condition expression defining the treatment set.
   */
  condition: string;
  label_definition: string;
  /**
   * @minItems 1
   */
  horizons_bars: [number, ...number[]];
  baseline: string;
  statistical_test: {
    name: string;
    alpha: number;
    alternative: "two-sided" | "greater" | "less";
    multiple_testing_correction: "none" | "bonferroni" | "holm" | "benjamini_hochberg";
  };
  overlap_handling: "non_overlapping" | "newey_west" | "block_bootstrap" | "none";
  random_seed: number | null;
  code_ref: string;
  provenance: Provenance;
  /**
   * Optional analysis settings and pre-registered decision rule (Engine 03). Optional, added in 1.0.0 without breaking existing payloads.
   */
  analysis?: {
    /**
     * Stability splits: 'year', 'quarter', 'month' or the name of a categorical column supplied with the inputs (e.g. regime labels).
     */
    split_by: string[];
    n_bootstrap: number;
    ci_level: number;
    min_sample_size: number;
    /**
     * Pre-registered deterministic accept/reject rule applied to the stored results.
     */
    decision_rule: {
      /**
       * @minItems 1
       */
      primary_horizons: [number, ...number[]];
      /**
       * Smallest effect (standardised, e.g. Hedges g) of practical interest.
       */
      min_effect_size: number;
      /**
       * Required share of split groups whose effect has the overall sign.
       */
      min_sign_consistency: number;
    };
  } | null;
}

/**
 * Engine 03 output. Results of one reproducible experiment run. Failed runs are retained.
 */
export interface ExperimentResult {
  schema_version: "1.0.0";
  result_id: string;
  experiment_id: string;
  run_id: string;
  code_commit: string | null;
  started_at: UtcTimestamp;
  finished_at: UtcTimestamp;
  status: "completed" | "failed";
  error: string | null;
  sample_size: number;
  tests: {
    name: string;
    horizon_bars: number;
    statistic: number | null;
    p_value: number | null;
    p_value_adjusted: number | null;
    effect_size: number | null;
    effect_size_name: string;
    ci_low: number | null;
    ci_high: number | null;
    ci_level: number | null;
    n_treatment: number;
    n_baseline: number;
    treatment_mean: number | null;
    baseline_mean: number | null;
    significant_after_correction: boolean | null;
  }[];
  warnings: string[];
  artifacts: SourceRef[];
  dataset_hashes: Sha256[];
  provenance: Provenance;
}

/**
 * Versioned, documented formula for a derived metric or feature. Any change to the formula requires a new version.
 */
export interface FeatureDefinition {
  schema_version: "1.0.0";
  name: string;
  version: number;
  description: string;
  /**
   * Precise formula in plain text/LaTeX-like notation.
   */
  formula: string;
  inputs: string[];
  unit: string;
  lookback_bars: number | null;
  uses_only_closed_bars: true;
  code_ref: string;
  provenance: Provenance;
}

/**
 * Engine 03 output. A falsifiable, measurable hypothesis.
 */
export interface Hypothesis {
  schema_version: "1.0.0";
  hypothesis_id: string;
  question_id: string;
  statement: string;
  null_hypothesis: string;
  alternative_hypothesis: string;
  /**
   * @minItems 1
   */
  variables: [
    {
      name: string;
      definition: string;
      feature_ref: string | null;
    },
    ...{
      name: string;
      definition: string;
      feature_ref: string | null;
    }[]
  ];
  /**
   * @minItems 1
   */
  horizons: [string, ...string[]];
  expected_direction: "positive" | "negative" | "two_sided";
  falsification_criteria: string;
  status: "proposed" | "testing" | "accepted" | "rejected" | "inconclusive";
  origin: "human" | "ai" | "system";
  ai_output_id: string | null;
  review_status: ReviewStatus;
  provenance: Provenance;
}

/**
 * Engine 01 output. Immutable reference to a validated historical market dataset (candles, trades, order book, derivatives). Covers CandleDatasetReference and TradeDatasetReference via dataset_kind. Raw, normalized and derived layers are distinguished by 'layer'.
 */
export interface MarketDataReference {
  schema_version: "1.0.0";
  reference_id: string;
  dataset: DatasetRef;
  dataset_kind:
    | "candles"
    | "agg_trades"
    | "trades"
    | "order_book_snapshots"
    | "order_book_depth"
    | "funding_rates"
    | "open_interest"
    | "liquidations"
    | "mark_price"
    | "premium_index"
    | "index_price"
    | "agg_trade_bars"
    | "book_depth"
    | "market_metrics";
  /**
   * DatasetStore layer of the referenced version: raw (as received), normalized (canonical), derived (computed). Optional, added in 1.0.0 without breaking existing payloads.
   */
  layer?: ("raw" | "normalized" | "derived") | null;
  instrument: InstrumentRef;
  timeframe?: Timeframe | null;
  time_range: TimeRange;
  row_count: number;
  quality_report_id?: string | null;
  provenance: Provenance;
}

/**
 * Engine 04 output. Regime classification for one closed candle, using only information available at feature_timestamp.
 */
export interface MarketRegime {
  schema_version: "1.0.0";
  regime_id: string;
  instrument: InstrumentRef;
  timeframe: Timeframe;
  feature_timestamp: UtcTimestamp;
  classified_at: UtcTimestamp;
  regime_label:
    | "bullish_low_vol"
    | "bullish_high_vol"
    | "bearish_low_vol"
    | "bearish_high_vol"
    | "sideways_low_vol"
    | "sideways_high_vol"
    | "unknown";
  trend_state: "bullish" | "bearish" | "neutral" | "unknown";
  volatility_state: "low" | "normal" | "high" | "unknown";
  momentum_state: "positive" | "negative" | "neutral" | "unknown";
  liquidity_state: "healthy" | "thin" | "stressed" | "unavailable";
  derivatives_positioning: {
    funding_rate_zscore: number | null;
    open_interest_change_pct: number | null;
    status: FieldStatus;
  };
  confidence: number | null;
  confidence_calibrated: boolean;
  model: {
    model_id: string;
    model_version: SemVer;
    model_type: "rule_based" | "kmeans" | "gmm" | "hmm";
  };
  features: MetricValue[];
  provenance: Provenance;
}

/**
 * Engine 01 output. Measured state of an instrument as of the close of the last completed candle.
 */
export interface MarketSnapshot {
  schema_version: "1.0.0";
  snapshot_id: string;
  instrument: InstrumentRef;
  timeframe: Timeframe;
  as_of: UtcTimestamp;
  last_candle_open_time: UtcTimestamp;
  close_price: DecimalString;
  metrics: MetricValue[];
  data_quality_status: "ok" | "degraded" | "failed";
  quality_report_id: string | null;
  source_datasets: DatasetRef[];
  provenance: Provenance;
}

/**
 * Engine 02 output. One underlying real-world event, grouping all articles that report it.
 */
export interface NewsEvent {
  schema_version: "1.0.0";
  event_id: string;
  canonical_title: string;
  summary: string | null;
  category:
    | "monetary_policy"
    | "macro_release"
    | "institutional_etf"
    | "regulation_legal"
    | "geopolitical"
    | "crypto_ecosystem"
    | "exchange_incident"
    | "hack_exploit"
    | "protocol_development"
    | "bitcoin_network"
    | "cross_market"
    | "other";
  event_type: string;
  /**
   * True if the event was on a known calendar before it happened.
   */
  scheduled: boolean;
  assets: string[];
  entities: {
    name: string;
    type: "organization" | "person" | "government" | "asset" | "protocol" | "exchange" | "other";
  }[];
  geography: string[];
  first_published_at: UtcTimestamp | null;
  first_discovered_at: UtcTimestamp;
  /**
   * @minItems 1
   */
  articles: [
    {
      article_id: string;
      url: string;
      canonical_url: string;
      source_name: string;
      source_type: "primary_official" | "primary_company" | "secondary_news" | "aggregator" | "social";
      published_at: UtcTimestamp | null;
      discovered_at: UtcTimestamp;
      headline: string;
    },
    ...{
      article_id: string;
      url: string;
      canonical_url: string;
      source_name: string;
      source_type: "primary_official" | "primary_company" | "secondary_news" | "aggregator" | "social";
      published_at: UtcTimestamp | null;
      discovered_at: UtcTimestamp;
      headline: string;
    }[]
  ];
  verification_status: "unverified" | "corroborated" | "verified_primary" | "disputed" | "retracted";
  primary_source_url: string | null;
  provenance: Provenance;
}

/**
 * Engine 01 output. Point-in-time order book with sequence-validation status.
 */
export interface OrderBookSnapshot {
  schema_version: "1.0.0";
  snapshot_id: string;
  instrument: InstrumentRef;
  exchange_time: UtcTimestamp | null;
  receive_time: UtcTimestamp;
  last_update_id: number;
  depth_limit: number;
  /**
   * [price, quantity], best first
   */
  bids: [unknown, unknown][];
  /**
   * [price, quantity], best first
   */
  asks: [unknown, unknown][];
  sequence_status: "in_sync" | "resynced" | "gap_detected";
  sampling_interval_ms: number | null;
  provenance: Provenance;
}

/**
 * Engine 07 output. Order state with fills. client_order_id is the idempotency key.
 */
export interface OrderRecord {
  schema_version: "1.0.0";
  order_id: string;
  client_order_id: string;
  request_id: string;
  exchange_order_id: string | null;
  mode: "paper" | "live";
  instrument: InstrumentRef;
  side: "buy" | "sell";
  order_type: "market" | "limit";
  quantity: DecimalString;
  limit_price: DecimalString | null;
  status: "new" | "submitted" | "partially_filled" | "filled" | "cancelled" | "rejected" | "expired";
  filled_quantity: DecimalString;
  avg_fill_price: DecimalString | null;
  fills: {
    fill_id: string;
    price: DecimalString;
    quantity: DecimalString;
    fee: DecimalString;
    fee_asset: string;
    liquidity: "maker" | "taker";
    filled_at: UtcTimestamp;
  }[];
  reject_reason: string | null;
  submitted_at: UtcTimestamp | null;
  updated_at: UtcTimestamp;
  provenance: Provenance;
}

/**
 * Engine 07 output. Position state; reconciled against exchange (or simulated exchange) state.
 */
export interface PositionSnapshot {
  schema_version: "1.0.0";
  snapshot_id: string;
  mode: "paper" | "live";
  instrument: InstrumentRef;
  strategy: StrategyRef | null;
  quantity: DecimalString;
  avg_entry_price: DecimalString | null;
  mark_price: DecimalString | null;
  unrealized_pnl_quote: number | null;
  realized_pnl_quote: number;
  funding_paid_quote: number;
  as_of: UtcTimestamp;
  reconciled: boolean;
  reconciliation_diff: string | null;
  provenance: Provenance;
}

/**
 * Engine 03 output. Independent critique of a hypothesis, experiment or finding.
 */
export interface ResearchCritique {
  schema_version: "1.0.0";
  critique_id: string;
  target_type: "hypothesis" | "experiment" | "result" | "finding" | "strategy";
  target_id: string;
  issues: {
    category:
      | "leakage"
      | "lookahead"
      | "confounder"
      | "multiple_testing"
      | "sample_size"
      | "overfitting"
      | "overlapping_samples"
      | "data_quality"
      | "regime_dependence"
      | "alternative_explanation"
      | "causality_claim"
      | "other";
    severity: "info" | "minor" | "major" | "blocking";
    description: string;
    suggested_check: string | null;
  }[];
  overall: "no_blocking_issues" | "needs_revision" | "blocking";
  critic: "deterministic" | "ai" | "human";
  ai_output_id: string | null;
  review_status: ReviewStatus;
  provenance: Provenance;
}

/**
 * Engine 07 output consumed by Engines 03/05/06. Research task created from execution deviations.
 */
export interface ResearchFeedbackTask {
  schema_version: "1.0.0";
  task_id: string;
  source_type: "strategy_health" | "execution_quality" | "trade_outcome" | "data_quality" | "manual";
  source_id: string;
  strategy: StrategyRef | null;
  title: string;
  description: string;
  priority: "low" | "medium" | "high";
  target_engine: "engine03" | "engine05" | "engine06";
  status: "open" | "in_progress" | "done" | "wont_do";
  provenance: Provenance;
}

/**
 * Engine 03 output. Conclusion about a hypothesis. Never auto-accepted from AI text; 'decided_by' must be human or deterministic rule.
 */
export interface ResearchFinding {
  schema_version: "1.0.0";
  finding_id: string;
  hypothesis_id: string;
  /**
   * @minItems 1
   */
  experiment_result_ids: [string, ...string[]];
  conclusion: "accepted" | "rejected" | "inconclusive";
  summary: string;
  evidence_type: "correlational" | "quasi_experimental";
  limitations: string[];
  periods_tested: TimeRange[];
  regimes_tested: string[];
  critique_ids: string[];
  decided_by: {
    type: "human" | "rule";
    id: string;
  };
  review_status: ReviewStatus;
  provenance: Provenance;
}

/**
 * Engine 03 output. A research question derived from an observation.
 */
export interface ResearchQuestion {
  schema_version: "1.0.0";
  question_id: string;
  title: string;
  description: string;
  observation: string | null;
  status: "open" | "in_progress" | "answered" | "abandoned";
  priority: "low" | "medium" | "high";
  tags: string[];
  origin: "human" | "ai" | "system";
  ai_output_id: string | null;
  review_status: ReviewStatus;
  provenance: Provenance;
}

/**
 * Engine 06 output. Deterministic risk evaluation. AI cannot produce or override this.
 */
export interface RiskAssessment {
  schema_version: "1.0.0";
  assessment_id: string;
  subject_type: "execution_request" | "strategy" | "portfolio";
  subject_id: string;
  policy_id: string;
  policy_version: number;
  decision: "approve" | "reject";
  /**
   * @minItems 1
   */
  checks: [
    {
      check: string;
      passed: boolean;
      limit: number | string | boolean | null;
      observed: number | string | boolean | null;
      message: string;
    },
    ...{
      check: string;
      passed: boolean;
      limit: number | string | boolean | null;
      observed: number | string | boolean | null;
      message: string;
    }[]
  ];
  evaluated_at: UtcTimestamp;
  evaluator: "deterministic";
  provenance: Provenance;
}

/**
 * Engine 02 output. Deterministic or human verification of an event's sources. Never produced by an LLM alone.
 */
export interface SourceVerification {
  schema_version: "1.0.0";
  verification_id: string;
  event_id: string;
  status: "unverified" | "corroborated" | "verified_primary" | "disputed" | "retracted";
  primary_source_url: string | null;
  corroborating_urls: string[];
  independent_source_count: number;
  conflicting_claims: string[];
  /**
   * Rules applied, e.g. 'official_domain_match'.
   */
  method: string[];
  verified_by: {
    type: "human" | "system";
    id: string;
  };
  checked_at: UtcTimestamp;
  notes: string | null;
  provenance: Provenance;
}

/**
 * Engine 06 output. Stage transition decision for one exact strategy version.
 */
export type StrategyApproval = {
  [k: string]: unknown;
} & {
  schema_version: "1.0.0";
  approval_id: string;
  strategy: StrategyRef;
  stage_from: StrategyStage;
  stage_to: StrategyStage;
  decision: "approved" | "rejected" | "paused" | "returned_for_research";
  validation_report_id: string | null;
  approver: Actor;
  reason: string;
  decided_at: UtcTimestamp;
  provenance: Provenance;
};

/**
 * Engine 05 output. Strategy version proposed to Engine 06. Cannot self-approve.
 */
export interface StrategyCandidate {
  schema_version: "1.0.0";
  candidate_id: string;
  strategy: StrategyRef;
  /**
   * @minItems 1
   */
  backtest_run_ids: [string, ...string[]];
  in_sample_metrics: PerformanceMetrics;
  /**
   * Number of parameter combinations tried (for multiple-testing awareness).
   */
  parameter_trials: number;
  requested_stage: StrategyStage;
  rank_score: number | null;
  notes: string | null;
  provenance: Provenance;
}

/**
 * Engine 07 output. Live/paper performance vs validated expectations.
 */
export interface StrategyHealthReport {
  schema_version: "1.0.0";
  report_id: string;
  strategy: StrategyRef;
  mode: "paper" | "live";
  period: TimeRange;
  observed_metrics: PerformanceMetrics;
  expected_metrics: PerformanceMetrics | null;
  status: "healthy" | "watch" | "degraded" | "halted";
  deviations: {
    metric: string;
    expected: number | null;
    observed: number | null;
    z_score: number | null;
    message: string;
  }[];
  recommended_action: "none" | "investigate" | "pause" | "retire";
  provenance: Provenance;
}

/**
 * Engine 05 output. Deterministic signal computed after a bar closes. Not an order.
 */
export interface StrategySignal {
  schema_version: "1.0.0";
  signal_id: string;
  strategy: StrategyRef;
  instrument: InstrumentRef;
  timeframe: Timeframe;
  bar_close_time: UtcTimestamp;
  generated_at: UtcTimestamp;
  action: "enter_long" | "enter_short" | "exit_long" | "exit_short" | "hold";
  /**
   * Desired fraction of allowed exposure; sign = direction.
   */
  target_exposure: number;
  reason: string;
  rule_ids: string[];
  features: MetricValue[];
  regime_id: string | null;
  mode: TradingMode;
  idempotency_key: string;
  provenance: Provenance;
}

/**
 * Engine 05 output. Complete, versioned, deterministic strategy definition. Every threshold carries a rationale.
 */
export interface StrategySpecification {
  schema_version: "1.0.0";
  strategy_id: string;
  version: SemVer;
  name: string;
  /**
   * 'benchmark' = reference strategy (e.g. buy-and-hold) used only for comparison; never a candidate.
   */
  family: "trend_following" | "mean_reversion" | "breakout" | "momentum" | "event_driven" | "benchmark";
  stage: StrategyStage;
  instrument: InstrumentRef;
  timeframe: Timeframe;
  context_timeframe: Timeframe | null;
  /**
   * @minItems 1
   */
  required_data: [string, ...string[]];
  features: {
    name: string;
    feature_ref: string | null;
    definition: string;
  }[];
  entry_rules: {
    rule_id: string;
    description: string;
    /**
     * Deterministic expression over named features of CLOSED bars.
     */
    expression: string;
    side: "long" | "short";
  }[];
  exit_rules: {
    rule_id: string;
    description: string;
    /**
     * Deterministic expression over named features of CLOSED bars.
     */
    expression: string;
  }[];
  stop_loss: {
    type: "atr_multiple" | "percent" | "fixed_price";
    value: number;
  } | null;
  take_profit: {
    type: "atr_multiple" | "percent" | "r_multiple";
    value: number;
  } | null;
  position_sizing: {
    method: "fixed_fraction" | "volatility_target" | "fixed_notional";
    params: {};
  };
  max_holding_bars: number | null;
  cost_assumptions: CostAssumptions;
  regime_constraints: {
    allowed_regimes: string[];
    blocked_regimes: string[];
  };
  invalidating_conditions: string[];
  parameters: {
    name: string;
    value: number | string | boolean;
    rationale: string;
    research_ref: string | null;
  }[];
  code_ref: {
    module: string;
    entrypoint: string;
    code_commit: string | null;
  };
  research_finding_ids: string[];
  parent_version: SemVer | null;
  change_reason: string | null;
  provenance: Provenance;
}

/**
 * Engine 07 output. Round-trip trade outcome with full cost attribution. Feeds research.
 */
export interface TradeOutcome {
  schema_version: "1.0.0";
  outcome_id: string;
  strategy: StrategyRef;
  mode: TradingMode;
  instrument: InstrumentRef;
  direction: "long" | "short";
  entry_time: UtcTimestamp;
  exit_time: UtcTimestamp;
  entry_price: DecimalString;
  exit_price: DecimalString;
  quantity: DecimalString;
  gross_pnl_quote: number;
  fees_quote: number;
  slippage_quote: number;
  funding_quote: number;
  net_pnl_quote: number;
  return_pct: number;
  holding_bars: number;
  regime_label_at_entry: string | null;
  exit_reason:
    "signal" | "stop_loss" | "take_profit" | "max_holding" | "risk_limit" | "kill_switch" | "manual" | "end_of_data";
  signal_ids: string[];
  order_ids: string[];
  provenance: Provenance;
}

/**
 * Engine 06 output consumed by Engine 07. Permission for one exact strategy version to trade in one mode.
 */
export interface TradingPermission {
  schema_version: "1.0.0";
  permission_id: string;
  strategy: StrategyRef;
  mode: "paper" | "live";
  instrument: InstrumentRef;
  granted_at: UtcTimestamp;
  expires_at: UtcTimestamp | null;
  risk_policy_id: string;
  risk_policy_version: number;
  max_position_notional_quote: number;
  max_leverage: number;
  approval_id: string;
  revoked: boolean;
  revoked_at: UtcTimestamp | null;
  revoked_reason: string | null;
  provenance: Provenance;
}

/**
 * Engine 06 output. Independent validation outcome for one strategy version.
 */
export interface ValidationReport {
  schema_version: "1.0.0";
  report_id: string;
  request_id: string;
  strategy: StrategyRef;
  target_stage: StrategyStage;
  decision: "pass" | "fail" | "needs_more_research";
  /**
   * @minItems 1
   */
  gates: [
    {
      gate: string;
      passed: boolean;
      metric: string | null;
      value: number | null;
      threshold: number | null;
      comparator: (">" | ">=" | "<" | "<=" | "==") | null;
      details: string | null;
    },
    ...{
      gate: string;
      passed: boolean;
      metric: string | null;
      value: number | null;
      threshold: number | null;
      comparator: (">" | ">=" | "<" | "<=" | "==") | null;
      details: string | null;
    }[]
  ];
  in_sample_metrics: PerformanceMetrics;
  out_of_sample_metrics: PerformanceMetrics | null;
  walk_forward_folds: {
    fold: number;
    train: TimeRange;
    test: TimeRange;
    metrics: PerformanceMetrics;
  }[];
  regime_breakdown: {
    regime_label: string;
    metrics: PerformanceMetrics;
  }[];
  cost_stress: {
    multiplier: number;
    metrics: PerformanceMetrics;
  }[];
  parameter_sensitivity: {
    parameter: string;
    values: (number | string | boolean)[];
    metric: string;
    results: (number | null)[];
  }[];
  leakage_checks: {
    gate: string;
    passed: boolean;
    metric: string | null;
    value: number | null;
    threshold: number | null;
    comparator: (">" | ">=" | "<" | "<=" | "==") | null;
    details: string | null;
  }[];
  validated_code_commit: string | null;
  random_seed: number | null;
  provenance: Provenance;
  /**
   * Versioned gate policy whose thresholds produced the decision. Optional for backward compatibility.
   */
  gate_policy?: {
    policy_id: string;
    version: number;
    content_hash: Sha256;
  } | null;
}

/**
 * Engine 06 input. Request to validate a strategy version for a target stage.
 */
export interface ValidationRequest {
  schema_version: "1.0.0";
  request_id: string;
  strategy: StrategyRef;
  target_stage: StrategyStage;
  /**
   * @minItems 1
   */
  datasets: [DatasetRef, ...DatasetRef[]];
  in_sample: TimeRange;
  out_of_sample: TimeRange;
  walk_forward: {
    train_bars: number;
    test_bars: number;
    step_bars: number;
    embargo_bars: number;
    /**
     * Anchored (expanding) train windows instead of rolling ones. Optional; default false.
     */
    anchored?: boolean;
  } | null;
  cost_stress_multipliers: number[];
  requested_by: Actor;
  provenance: Provenance;
  /**
   * Seed for every resampling step (bootstrap, perturbation). Optional; null = validator default.
   */
  random_seed?: number | null;
  /**
   * StrategyCandidate (Engine 05) that triggered the request; its parameter_trials feed multiple-testing corrections. Optional.
   */
  candidate_id?: string | null;
}

export const CONTRACT_TITLES = [
  "AIOutputRecord",
  "BacktestRequest",
  "DataQualityReport",
  "DerivativesSnapshot",
  "EconomicCalendarEvent",
  "EventImpactAssessment",
  "EventStudyRequest",
  "ExecutionQualityReport",
  "ExecutionRequest",
  "ExperimentDefinition",
  "ExperimentResult",
  "FeatureDefinition",
  "Hypothesis",
  "MarketDataReference",
  "MarketRegime",
  "MarketSnapshot",
  "NewsEvent",
  "OrderBookSnapshot",
  "OrderRecord",
  "PositionSnapshot",
  "ResearchCritique",
  "ResearchFeedbackTask",
  "ResearchFinding",
  "ResearchQuestion",
  "RiskAssessment",
  "SourceVerification",
  "StrategyApproval",
  "StrategyCandidate",
  "StrategyHealthReport",
  "StrategySignal",
  "StrategySpecification",
  "TradeOutcome",
  "TradingPermission",
  "ValidationReport",
  "ValidationRequest"
] as const;
export type ContractTitle = (typeof CONTRACT_TITLES)[number];

import { describe, expect, it } from "vitest";
import { CONTRACT_TITLES, ContractValidationError, ContractValidator, type MarketRegime } from "../src/index.js";

const v = new ContractValidator();
const instrument = {
  symbol: "BTCUSDT",
  base_asset: "BTC",
  quote_asset: "USDT",
  venue: "binance",
  market_type: "spot",
} as const;
const provenance = {
  producer: "engine04.regime.test",
  producer_version: "1.0.0",
  code_commit: null,
  created_at: "2024-01-01T00:00:00Z",
  sources: [],
  notes: null,
};

function regime(overrides: Partial<MarketRegime> = {}): MarketRegime {
  return {
    schema_version: "1.0.0",
    regime_id: "rg_1",
    instrument,
    timeframe: "1h",
    feature_timestamp: "2024-01-01T10:00:00Z",
    classified_at: "2024-01-01T10:00:01Z",
    regime_label: "unknown",
    trend_state: "unknown",
    volatility_state: "unknown",
    momentum_state: "unknown",
    liquidity_state: "unavailable",
    derivatives_positioning: { funding_rate_zscore: null, open_interest_change_pct: null, status: "unavailable" },
    confidence: null,
    confidence_calibrated: false,
    model: { model_id: "rules", model_version: "1.0.0", model_type: "rule_based" },
    features: [],
    provenance,
    ...overrides,
  };
}

describe("ContractValidator", () => {
  it("knows every generated contract title", () => {
    expect(v.titles()).toEqual([...CONTRACT_TITLES].sort());
  });
  it("accepts a valid payload", () => {
    expect(() => v.validate("MarketRegime", regime())).not.toThrow();
  });
  it("rejects non-UTC timestamps and unknown fields", () => {
    expect(() => v.validate("MarketRegime", regime({ feature_timestamp: "2024-01-01T10:00:00+02:00" }))).toThrow(
      ContractValidationError,
    );
    expect(() => v.validate("MarketRegime", { ...regime(), extra: 1 })).toThrow(ContractValidationError);
  });
  it("enforces that AI cannot approve strategies", () => {
    const approval = {
      schema_version: "1.0.0",
      approval_id: "a",
      strategy: { strategy_id: "BTC-001", strategy_version: "1.0.0" },
      stage_from: "paper_trading",
      stage_to: "human_approval",
      decision: "approved",
      validation_report_id: null,
      approver: { type: "ai", id: "claude" },
      reason: "x",
      decided_at: "2024-01-01T00:00:00Z",
      provenance,
    };
    expect(() => v.validate("StrategyApproval", approval)).toThrow(ContractValidationError);
    expect(() => v.validate("StrategyApproval", { ...approval, approver: { type: "human", id: "me" } })).not.toThrow();
  });
});

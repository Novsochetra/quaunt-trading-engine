# Architecture Overview

Modular monolith (ADR 0001). Python owns quantitative and decision logic; TypeScript owns
contract types, live streaming, API and dashboard (ADR 0002).

```text
 data.binance.vision / data-api / WS          RSS / official sources / calendars
            |                                              |
 [01] quantlab.market  + ts/market-collector     [02] quantlab.news
   raw -> normalized -> derived Parquet            articles -> events -> verification
   (DatasetStore, SHA-256, immutable)              point-in-time event lists
            |  MarketDataReference, MarketSnapshot,      |  NewsEvent, EconomicCalendarEvent,
            |  DataQualityReport, DerivativesSnapshot    |  EventStudyRequest
            +--------------------+-----------------------+
                                 v
                   [03] quantlab.research  (hypotheses, experiments, stats, critic, KB)
                                 |  ResearchFinding
                 +---------------+----------------+
                 v                                v
       [04] quantlab.regime                 knowledge base
                 |  MarketRegime
                 v
       [05] quantlab.strategy + quantlab.sim (cost model, backtests)
                 |  StrategySpecification, StrategyCandidate
                 v
       [06] quantlab.validation + quantlab.risk  --- human approval gate
                 |  ValidationReport, StrategyApproval, TradingPermission, RiskAssessment
                 v
       [07] quantlab.execution (paper; live disabled by default)
                 |  OrderRecord, PositionSnapshot, TradeOutcome, StrategyHealthReport
                 +--> ResearchFeedbackTask --> [03]/[05]/[06]

  quantlab.ai (Claude) sits on top: reads contracts, writes DRAFT records + AIOutputRecord.
  No engine imports it; it cannot approve, trade or override risk (schema + architecture tests).
```

## Persistence
* PostgreSQL: reference data, `dataset_versions`, `feature_definitions`, append-only
  `contract_records` (every inter-engine payload, validated), `audit_logs`, `ai_outputs`, plus
  per-engine tables (see each engine doc).
* Parquet under `$QUANTLAB_DATA_DIR/{raw,normalized,derived}/<dataset_id>/vNNNNN/`.

## Safety invariants (tested)
1. No engine imports the AI layer (`tests/architecture`).
2. AI actors cannot approve strategies; `controlled_live_eligible` requires a human
   (`StrategyApproval` schema, enforced at every serialization).
3. Live trading is off unless `QUANTLAB_LIVE_TRADING_ENABLED=true` *and* a human-approved live
   permission exists *and* the deterministic risk guard approves.
4. Contract and audit records are append-only (DB triggers).
5. Datasets are immutable and hash-verified on read.

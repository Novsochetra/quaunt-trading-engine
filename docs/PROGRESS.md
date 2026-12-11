# Implementation Progress

Status legend: `[x]` done (tests + acceptance criteria verified) · `[~]` in progress · `[ ]` not started · `[!]` blocked (see note)

## Foundation (master plan §13, §14, §21 first task)
- [x] Monorepo: Python package `quantlab` (uv), pnpm TS workspace, SQL migrations
- [x] Canonical JSON Schema contracts (35) + generated Pydantic & TS types + drift checks
- [x] Runtime contract validation (Python `jsonschema`, TS `ajv`) incl. conditional rules
- [x] UTC/candle-boundary time utilities with tests
- [x] Config (live trading off by default), JSON logging with secret redaction
- [x] Migration runner (ordered, checksummed, advisory-locked) + foundation schema
- [x] Immutable content-addressed Parquet `DatasetStore` + registry
- [x] Append-only `contract_records` store and `audit_logs`
- [x] Architecture boundary tests (no engine imports AI)
- [x] ADRs 0001-0006, conventions

## Engine 01 - Market Intelligence
- [ ] Exchange adapters (bulk archive, spot REST, WebSocket)
- [ ] Candle collector 1H/4H (+ closed-candle semantics, backfill)
- [ ] Trade collector
- [ ] Order book collector (snapshot + diff, sequence validation, resync)
- [ ] Derivatives collector (funding, OI, basis; liquidations marked unavailable)
- [ ] Market metrics + feature definitions
- [ ] Data quality monitor
- [ ] Historical store integration, MarketSnapshot
- [ ] Acceptance criteria verified

## Engine 02 - News & Event Intelligence
- [ ] News collector (RSS/official sources)
- [ ] Economic calendar
- [ ] Deduplication / event grouping
- [ ] Source verification (deterministic)
- [ ] Event classification
- [ ] AI impact assessment (via AI layer, draft hypotheses)
- [ ] Historical event research hand-off (EventStudyRequest)
- [ ] Acceptance criteria verified

## AI layer (cross-cutting, plan §5.4, §15)
- [ ] Provider abstraction (Claude + deterministic fake)
- [ ] Versioned prompt registry
- [ ] AIOutputRecord persistence + human review workflow
- [ ] Agent workflows (news analyst, quant researcher, critic, report writer, risk analyst)

## Engine 03 - Market Research
- [ ] Research question / hypothesis records
- [ ] Experiment definitions & runs (reproducible)
- [ ] Statistical analyzer (+ multiple testing, overlap handling)
- [ ] Event study analyzer
- [ ] Deterministic research critic
- [ ] Knowledge base + reports
- [ ] Acceptance criteria verified

## Engine 04 - Market Regime
- [ ] Feature normalization (point-in-time)
- [ ] Rule-based baseline classifier
- [ ] Statistical models (clustering / HMM) compared to baseline
- [ ] Confidence, transitions, regime store, performance analyzer
- [ ] Acceptance criteria verified

## Engine 05 - Strategy Research
- [ ] Strategy specification registry + versioning
- [ ] Deterministic signal generation
- [ ] Cost model (fees, slippage, funding) shared via `quantlab.sim`
- [ ] Vectorized + event-driven backtests
- [ ] Parameter research tracking, candidates
- [ ] Acceptance criteria verified

## Engine 06 - Validation & Risk
- [ ] Leakage / methodology checks
- [ ] OOS, walk-forward, purged/embargoed validation
- [ ] Cost stress, parameter sensitivity, regime robustness, tail risk
- [ ] Approval manager (promotion lifecycle, human gate)
- [ ] Deterministic risk policies, kill switch
- [ ] Acceptance criteria verified

## Engine 07 - Execution & Learning
- [ ] Signal router, permission checker, pre-trade risk guard
- [ ] Paper order manager (idempotent), position reconciliation
- [ ] Trade journal, attribution, strategy health, research feedback
- [ ] Live mode disabled behind explicit gates
- [ ] Acceptance criteria verified

## Dashboard & integration
- [ ] Read API
- [ ] Dashboard (8 sections)
- [ ] End-to-end pipeline test

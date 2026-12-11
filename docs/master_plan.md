# AI Quant Research & Trading Lab

## Master Architecture and Implementation Plan

**Version:** 1.0\
**Date:** 2026-12-11\
**Initial scope:** BTC/USDT on Binance Spot and USD-M Perpetual\
**Primary timeframe:** 1H\
**Context timeframe:** 4H\
**Initial operating mode:** Research, backtesting, and paper trading
only\
**Long-term objective:** Build a research-driven quantitative system
that studies market behavior, evaluates hypotheses, validates
strategies, and executes only strategies that pass strict risk and
validation gates.

------------------------------------------------------------------------

# 1. Project Vision

Build an AI-assisted quantitative research and trading platform---not an
LLM that guesses whether BTC will rise or fall.

The platform should:

1.  Collect reliable market, derivatives, macro, and news data.
2.  Preserve raw data with timestamps and provenance.
3.  Measure and explain market behavior.
4.  Discover and test quantitative hypotheses.
5.  Classify market regimes.
6.  Develop strategy candidates from measurable evidence.
7.  Validate strategies using realistic, leakage-resistant methods.
8.  Paper trade approved candidates.
9.  Eventually execute approved strategies under deterministic risk
    controls.
10. Feed execution outcomes and new observations back into the research
    process.

**Core principle:** AI accelerates research, coding, interpretation, and
documentation. Deterministic, testable software performs calculations,
validation, risk checks, and order execution. An LLM must never be the
final authority for placing a trade or bypassing a risk control.

A profitable outcome is not guaranteed. The system's purpose is to
improve research quality, decision-making, and risk discipline.

------------------------------------------------------------------------

# 2. Initial Scope and Non-Goals

## 2.1 Initial scope

-   Asset: BTC/USDT.
-   Venues: Binance Spot and Binance USD-M Perpetual.
-   Main research timeframe: 1H.
-   Context timeframe: 4H.
-   Additional data: trades, order book snapshots, funding rates, open
    interest, liquidations where reliably available, macro events, and
    news.
-   Learning approach: offline research and model training initially.
-   Trading mode: historical backtesting, then paper trading.
-   AI assistant: Claude for research assistance, code generation,
    interpretation, and critique.
-   Quantitative computation: Python.
-   Application services and exchange integration: Node.js/TypeScript.
-   Storage: PostgreSQL for structured metadata and Parquet for
    historical time-series data.

## 2.2 Explicit non-goals for V1

Do not start with:

-   Multiple crypto assets or broad multi-asset trading.
-   Reinforcement learning.
-   Large deep-learning models without a demonstrated baseline
    advantage.
-   Autonomous live trading.
-   Automatic strategy parameter changes based on recent losses.
-   Complex microservices or Kubernetes.
-   LLM-generated buy/sell decisions.
-   Unverified social-media rumors as factual event data.

Keep the first version modular and simple. Start as a modular monolith
with clear engine boundaries. Split services only when scale,
reliability, or deployment needs justify it.

------------------------------------------------------------------------

# 3. Seven-Engine Architecture

The platform consists of seven engines.

  -----------------------------------------------------------------------
  \#                Engine            Primary           Main output
                                      responsibility    
  ----------------- ----------------- ----------------- -----------------
  01                Market            Collect,          Market snapshots
                    Intelligence      validate, store,  and historical
                                      and measure       datasets
                                      market data       

  02                News & Event      Collect, verify,  Structured news
                    Intelligence      classify, and     events and event
                                      assess events     calendar

  03                Market Research   Turn observations Research findings
                                      into testable     and experiment
                                      hypotheses and    reports
                                      findings          

  04                Market Regime     Classify current  Regime state and
                                      and historical    confidence
                                      market conditions 

  05                Strategy Research Convert research  Versioned
                                      into explicit     strategy
                                      strategy          specifications
                                      candidates        and signals

  06                Validation & Risk Challenge         Validation
                                      strategies and    decisions and
                                      enforce risk      risk approvals
                                      constraints       

  07                Execution &       Paper trade,      Orders,
                    Learning          later execute     positions, trade
                                      approved          outcomes,
                                      strategies, and   feedback
                                      record outcomes   
  -----------------------------------------------------------------------

## 3.1 Data and decision flow

``` text
Exchange APIs / WebSockets       News / Official Sources / Calendars
             |                                  |
             v                                  v
  01. Market Intelligence             02. News & Event Intelligence
             |                                  |
             +----------------+-----------------+
                              |
                              v
                    03. Market Research
                              |
                  +-----------+-----------+
                  |                       |
                  v                       v
          04. Market Regime       Research Knowledge Base
                  |
                  v
          05. Strategy Research
                  |
                  v
          06. Validation & Risk
                  |
             Approval gate
                  |
                  v
          07. Execution & Learning
                  |
                  +------ feedback to research,
                          strategy, and validation
```

Engines communicate through versioned, typed contracts and persisted
records---not informal agent conversations.

------------------------------------------------------------------------

# 4. Technology Architecture

Use the following as defaults. Confirm compatibility and choose stable,
maintained versions during implementation.

  -----------------------------------------------------------------------
  Area                    Preferred technology    Responsibility
  ----------------------- ----------------------- -----------------------
  API and orchestration   Node.js + TypeScript    API, job orchestration,
                                                  exchange adapters

  Quantitative research   Python                  Data analysis,
                                                  statistics, ML,
                                                  backtesting

  Exchange integration    CCXT plus native        Historical and live
                          Binance WebSocket/API   exchange data
                          adapters where needed   

  Structured storage      PostgreSQL              Metadata, events,
                                                  experiments,
                                                  strategies, trades

  Historical time-series  Parquet                 Efficient immutable
                                                  historical datasets

  Data processing         Polars, Pandas, NumPy   Transformations and
                                                  analysis

  Statistics              SciPy, Statsmodels      Statistical testing and
                                                  inference

  ML baseline             Scikit-learn, XGBoost   Classification and
                                                  predictive baselines

  Deep learning           PyTorch, only when      Later experiments
                          justified               

  Experiment tracking     MLflow                  Parameters, metrics,
                                                  artifacts, model
                                                  versions

  Backtesting             VectorBT for            Strategy testing
                          exploration;            
                          event-driven simulator  
                          for execution realism   

  Cache/coordination      Redis, optional         Caching and short-lived
                                                  coordination

  Monitoring              Prometheus + Grafana,   Service and pipeline
                          optional initially      health

  AI research assistant   Claude API or supported Research, code
                          Claude tooling          assistance,
                                                  explanation, critique
  -----------------------------------------------------------------------

Do not make the live execution service dependent on an LLM response.

------------------------------------------------------------------------

# 5. Shared Engineering Standards

Every engine must follow these rules.

## 5.1 Data integrity

-   Store timestamps in UTC.
-   Preserve exchange event time, receive time, publication time, and
    discovery time where applicable.
-   Use explicit units and decimal precision.
-   Preserve raw source data where practical.
-   Track source, collection method, schema version, and ingestion time.
-   Make ingestion idempotent.
-   Detect duplicates, missing intervals, stale feeds, and malformed
    records.
-   Never silently fill missing market observations.
-   Clearly mark derived, estimated, delayed, and unavailable fields.

## 5.2 Reproducibility

Every research result must identify:

-   Dataset version or immutable dataset reference.
-   Date range.
-   Asset, venue, and timeframe.
-   Feature definitions and versions.
-   Code commit or experiment version.
-   Model and parameter versions.
-   Fees, slippage, funding, and execution assumptions.
-   Random seeds where relevant.

## 5.3 Time and look-ahead safety

-   Never use information before it was available.
-   Use event time and availability time correctly.
-   Avoid future candle values in features.
-   Use point-in-time macro and news data for historical tests.
-   Account for publication delays and revisions.
-   Prevent overlapping labels or samples from leaking across validation
    folds.
-   Use walk-forward or purged validation where appropriate.

## 5.4 AI boundaries

LLMs may:

-   Summarize source material.
-   Propose research questions.
-   Draft experiment code for human review.
-   Explain statistical outputs.
-   Critique assumptions and identify possible leakage.
-   Generate documentation and reports.

LLMs must not:

-   Invent data or citations.
-   Convert uncertain rumors into verified facts.
-   directly place or modify exchange orders.
-   bypass deterministic risk checks.
-   approve their own strategy for live deployment.
-   silently modify a validated strategy.
-   claim statistical significance without a defined test.

All AI outputs must be stored with model/provider, prompt or task
version, timestamp, source references, and an explicit status such as
`draft`, `reviewed`, or `accepted`.

------------------------------------------------------------------------

# 6. Engine 01 --- Market Intelligence Engine

## Mission

Provide reliable, timestamped market data and consistent market
measurements to every other engine.

## Modules

1.  **Exchange Adapter**
    -   Binance Spot and USD-M Perpetual.
    -   REST historical data.
    -   WebSocket live streams.
    -   Exchange status and connection health.
2.  **Candle Collector**
    -   OHLCV at 1H and 4H initially.
    -   Verify candle boundaries and closed-candle status.
    -   Backfill missing intervals.
3.  **Trade Collector**
    -   Aggregate trades or trade streams.
    -   Preserve aggressor-side information when supplied reliably.
4.  **Order Book Collector**
    -   Snapshot and incremental depth updates.
    -   Validate sequence numbers and resynchronize when gaps occur.
    -   Store sampling frequency and depth limits.
5.  **Derivatives Collector**
    -   Funding rate and funding timestamps.
    -   Open interest and observation timestamps.
    -   Liquidation data where accessible and reliable.
    -   Spot/perpetual basis where possible.
6.  **Market Metrics**
    -   Returns and log returns.
    -   Realized volatility.
    -   ATR.
    -   Volume statistics and relative volume.
    -   Trend and momentum measurements.
    -   Spread, depth, and imbalance where data quality permits.
7.  **Data Quality Monitor**
    -   Missing intervals.
    -   Duplicates.
    -   Outliers.
    -   Stale feeds.
    -   Timestamp drift.
    -   Exchange/API errors.
8.  **Historical Store**
    -   Immutable raw Parquet datasets.
    -   PostgreSQL metadata and dataset registry.

## How to use it

Example research workflow:

1.  Retrieve BTC 1H and 4H historical candles.
2.  Calculate realized volatility and returns.
3.  Compare current volatility with historical distributions.
4.  Identify compression and expansion periods.
5.  Publish a versioned market snapshot.
6.  Make the same validated data available to research and regime
    engines.

## Main outputs

-   `MarketSnapshot`
-   `CandleDatasetReference`
-   `TradeDatasetReference`
-   `OrderBookSnapshot`
-   `DerivativesSnapshot`
-   `DataQualityReport`

## Acceptance criteria

-   Historical candle ingestion is repeatable and idempotent.
-   Missing candle intervals are detected and backfilled.
-   UTC timestamps and candle-close semantics are tested.
-   WebSocket disconnects trigger recovery and resynchronization.
-   Raw data is retained separately from derived features.
-   Every derived metric has a documented formula and version.
-   Automated tests cover normal, duplicate, missing, delayed, and
    malformed data.

------------------------------------------------------------------------

# 7. Engine 02 --- News & Event Intelligence Engine

## Mission

Convert external information into timestamped, sourced, structured
events that can be studied alongside market data.

## Categories

-   Monetary policy and macroeconomics.
-   Inflation, employment, and economic releases.
-   Institutional activity and ETF developments.
-   Regulation and legal decisions.
-   Geopolitical events.
-   Crypto ecosystem events, exchange incidents, hacks, and protocol
    developments.
-   Bitcoin network, mining, and supply developments.
-   Cross-market developments affecting risk appetite.

## Modules

1.  **News Collector**
    -   RSS and licensed/provider APIs.
    -   Official institutional and government sources.
    -   Crypto news sources.
    -   Store original URL and source metadata.
2.  **Economic Calendar**
    -   Scheduled macro releases.
    -   FOMC and central-bank events.
    -   Consensus/forecast and actual values only when licensed and
        available.
    -   Preserve release timestamps and revisions.
3.  **Deduplication**
    -   Canonical URL matching.
    -   Headline similarity.
    -   Entity and event similarity.
    -   Group syndicated reports into one underlying event.
4.  **Source Verification**
    -   Identify primary versus secondary reporting.
    -   Link to original announcements.
    -   Track corroboration and conflicting claims.
    -   Never label a story verified merely because an LLM says so.
5.  **Event Classification**
    -   Category, assets, entities, geography, and event type.
    -   Distinguish scheduled events from unexpected events.
6.  **AI Impact Assessment**
    -   Novelty.
    -   BTC relevance.
    -   Potential transmission mechanism.
    -   Uncertainty and confidence.
    -   Potentially affected markets.
    -   Clearly label impact estimates as hypotheses, not proven
        predictions.
7.  **Historical Event Research**
    -   Link event records to market windows.
    -   Compare pre-event and post-event behavior.
    -   Use point-in-time availability to avoid look-ahead bias.

## How to use it

Example:

A central bank announces a policy decision.

1.  Discover the announcement.
2.  Locate the original official statement.
3.  Record publication and discovery timestamps.
4.  Classify it as a monetary-policy event.
5.  Extract relevant entities and affected assets.
6.  Compare the announcement with expectations if reliable data exists.
7.  Create an event-study task.
8.  Measure BTC returns, volume, volatility, funding, open interest,
    DXY, and yields around the event.

## Main outputs

-   `NewsEvent`
-   `EconomicCalendarEvent`
-   `SourceVerification`
-   `EventImpactAssessment`
-   `EventStudyRequest`

## Acceptance criteria

-   Original source URLs are preserved.
-   Publication and discovery times are separate.
-   Duplicate reporting is grouped.
-   Unverified claims remain explicitly unverified.
-   Scheduled and unscheduled events are distinguished.
-   AI assessments are traceable and reviewable.
-   Historical event studies use only information available at the time.

------------------------------------------------------------------------

# 8. Engine 03 --- Market Research Engine

## Mission

Discover, test, document, and challenge explanations of market behavior.

This is the scientific research layer of the platform.

## Modules

1.  Research Question Manager.
2.  Hypothesis Generator.
3.  Dataset and Feature Selector.
4.  Statistical Analyzer.
5.  Pattern and Relationship Analysis.
6.  Event Study Analyzer.
7.  Research Critic.
8.  Research Knowledge Base.
9.  Report Generator.

## Research lifecycle

``` text
Observation
    |
Research question
    |
Testable hypothesis
    |
Dataset and methodology
    |
Experiment
    |
Statistical evaluation
    |
Independent critique
    |
Accept / Reject / Inconclusive
    |
Knowledge base
```

## Example research questions

-   Does BTC volatility compression precede volatility expansion?
-   Does rising open interest during a trend add useful information?
-   Does aggressive buying predict short-term continuation?
-   Does liquidity depth change the effect of momentum?
-   Does BTC respond differently to macro surprises across regimes?
-   Are news events already reflected in price before publication?

## How to use it

Example hypothesis:

> Rising BTC open interest during a bullish trend is associated with
> stronger forward returns.

The engine should:

1.  Define bullish trend precisely.
2.  Define rising open interest precisely.
3.  Specify forward horizons, such as 1H, 4H, 12H, and 24H.
4.  Build a point-in-time dataset.
5.  Compare conditional outcomes with a suitable baseline.
6.  Calculate sample size, distributions, effect size, and uncertainty.
7.  Correct for multiple testing where appropriate.
8.  Test different regimes and periods.
9.  Ask the Research Critic to identify leakage, confounders, and
    alternative explanations.
10. Save the result as accepted, rejected, or inconclusive.

## Main outputs

-   `ResearchQuestion`
-   `Hypothesis`
-   `ExperimentDefinition`
-   `ExperimentResult`
-   `ResearchFinding`
-   `ResearchCritique`

## Acceptance criteria

-   Every hypothesis is falsifiable and measurable.
-   Experiments are reproducible.
-   Baselines are included.
-   Sample size and uncertainty are reported.
-   Multiple testing is considered.
-   Findings distinguish correlation from causation.
-   Failed and inconclusive experiments are retained.
-   No AI-generated explanation is automatically marked as proven.

------------------------------------------------------------------------

# 9. Engine 04 --- Market Regime Engine

## Mission

Describe the current market environment and its historical transitions
using measurable features.

## Initial regime dimensions

-   Trend: bullish, bearish, neutral.
-   Volatility: low, normal, high.
-   Momentum: positive, negative, neutral.
-   Liquidity: healthy, thin, stressed, or unavailable.
-   Derivatives positioning: measured independently, not reduced to
    simplistic long/short labels.

Initial combined regimes may include:

-   Bullish / low volatility.
-   Bullish / high volatility.
-   Bearish / low volatility.
-   Bearish / high volatility.
-   Sideways / low volatility.
-   Sideways / high volatility.

These are initial research categories, not universal market truths.

## Modules

1.  Feature Normalization.
2.  Rule-Based Baseline Classifier.
3.  Regime Model.
4.  Regime Confidence and Uncertainty.
5.  Transition Detector.
6.  Historical Regime Store.
7.  Regime Performance Analyzer.

## Model development sequence

1.  Begin with transparent statistical rules.
2.  Establish baseline classification.
3.  Evaluate clustering methods.
4.  Investigate Hidden Markov Models.
5.  Compare model stability and interpretability.
6.  Avoid overly frequent regime switching.
7.  Evaluate regime labels using out-of-sample data.

## How to use it

For every completed 1H candle:

1.  Retrieve validated market features.
2.  Calculate regime dimensions.
3.  Produce current classification and uncertainty.
4.  Store the classification with model version.
5.  Provide regime context to strategy research and monitoring.

## Main output

`MarketRegime`

Suggested fields:

-   Asset and venue.
-   Timeframe.
-   Regime label.
-   Trend state.
-   Volatility state.
-   Liquidity state.
-   Confidence or uncertainty.
-   Feature timestamp.
-   Model version.

## Acceptance criteria

-   No future information is used.
-   Labels are reproducible.
-   Confidence is calibrated or clearly marked as an uncalibrated model
    score.
-   Regime transitions are measurable.
-   Performance is evaluated across historical periods.
-   Unknown or ambiguous conditions are allowed.

------------------------------------------------------------------------

# 10. Engine 05 --- Strategy Research Engine

## Mission

Turn validated research findings into explicit, versioned, testable
trading strategies.

## Initial strategy families

1.  Trend following.
2.  Mean reversion.
3.  Breakout.
4.  Momentum.
5.  Event-driven strategies.

These are candidates for investigation, not assumptions of
profitability.

## Modules

1.  Strategy Idea Generator.
2.  Strategy Specification Registry.
3.  Feature Engineering.
4.  Signal Generator.
5.  Backtest Interface.
6.  Parameter Research.
7.  Strategy Versioning.
8.  Candidate Ranking and Reporting.

## Strategy specification requirements

Every strategy must define:

-   Asset and venue.
-   Timeframe.
-   Required data.
-   Feature definitions.
-   Entry conditions.
-   Exit conditions.
-   Stop-loss and take-profit logic, if used.
-   Position sizing method.
-   Maximum holding period.
-   Fees and funding assumptions.
-   Slippage assumptions.
-   Regime constraints.
-   Invalidating conditions.
-   Version and code reference.

## Example candidate

`BTC-001 — Regime-Aware Trend Following`

-   Market: BTC/USDT Perpetual.
-   Timeframe: 1H.
-   Context: 4H.
-   Entry: explicitly defined trend and momentum conditions.
-   Optional filters: volume and regime.
-   Exit: explicit invalidation, stop, and exit rules.
-   Sizing: volatility-adjusted.
-   Costs: exchange fees, slippage, and funding.
-   Status: research candidate only.

Do not invent thresholds without research. Record every threshold and
its rationale.

## How to use it

1.  Select an accepted or promising research finding.
2.  Draft a strategy specification.
3.  Translate the specification into deterministic code.
4.  Run exploratory backtests.
5.  Track all parameter variations.
6.  Send candidates to Engine 06.
7.  Preserve rejected strategy versions and reasons.

## Main outputs

-   `StrategySpecification`
-   `StrategyVersion`
-   `StrategySignal`
-   `BacktestRequest`
-   `StrategyCandidate`

## Acceptance criteria

-   Strategy rules are deterministic and documented.
-   Every result is tied to a code and parameter version.
-   Fees, slippage, and funding are modelled.
-   No future candle data is used.
-   Parameter searches are recorded.
-   The strategy cannot self-approve for execution.

------------------------------------------------------------------------

# 11. Engine 06 --- Validation & Risk Engine

## Mission

Independently evaluate strategy reliability and enforce non-bypassable
risk controls.

This engine must be able to reject strategies even when their backtests
look attractive.

## Validation modules

1.  Data Leakage Checker.
2.  Backtest Methodology Validator.
3.  Out-of-Sample Validator.
4.  Walk-Forward Validator.
5.  Purged/Embargoed Validation where appropriate.
6.  Cost and Slippage Stress Tester.
7.  Parameter Sensitivity Analyzer.
8.  Regime Robustness Analyzer.
9.  Drawdown and Tail Risk Analyzer.
10. Strategy Approval Manager.

## Risk modules

-   Maximum position size.
-   Maximum portfolio exposure.
-   Maximum leverage.
-   Maximum daily loss.
-   Maximum drawdown response.
-   Maximum open positions.
-   Stop-loss and order validation.
-   Exchange connection and stale-data checks.
-   Duplicate order prevention.
-   Emergency stop.
-   Manual kill switch.

## Validation metrics

At minimum:

-   Net return.
-   Gross return.
-   Profit factor.
-   Maximum drawdown.
-   Sharpe ratio.
-   Sortino ratio.
-   Trade count.
-   Win rate.
-   Average win/loss.
-   Expectancy.
-   Exposure and turnover.
-   Fees, slippage, and funding.
-   Performance by regime.
-   Out-of-sample performance.
-   Parameter sensitivity.

Do not use one metric as the sole approval criterion.

## Promotion lifecycle

``` text
Research Candidate
      |
Exploratory Backtest
      |
Methodology Review
      |
Out-of-Sample Validation
      |
Walk-Forward Validation
      |
Paper Trading
      |
Human Approval
      |
Controlled Live Eligibility
```

Every stage needs explicit acceptance criteria. A strategy can be
rejected, paused, or returned for more research.

## How to use it

1.  Receive a versioned strategy candidate.
2.  Verify data and backtest methodology.
3.  Re-run independent tests.
4.  Evaluate unseen periods and regimes.
5.  Stress realistic execution costs.
6.  Evaluate drawdowns and tail risks.
7.  Produce a validation report.
8.  Approve only for the next permitted stage.

## Main outputs

-   `ValidationRequest`
-   `ValidationReport`
-   `RiskAssessment`
-   `StrategyApproval`
-   `TradingPermission`

## Acceptance criteria

-   Risk checks are deterministic.
-   Approval is tied to a specific strategy version.
-   No AI agent can bypass a failed gate.
-   Paper trading is required before live eligibility.
-   Risk limits are configurable, tested, and audited.
-   Emergency shutdown works independently of the AI system.

------------------------------------------------------------------------

# 12. Engine 07 --- Execution & Continuous Learning Engine

## Mission

Execute approved strategies, control live operational risk, and record
outcomes for further research.

## Modules

1.  Signal Router.
2.  Strategy Permission Checker.
3.  Portfolio Manager.
4.  Position Sizer.
5.  Pre-Trade Risk Guard.
6.  Order Manager.
7.  Exchange Adapter.
8.  Position Reconciliation.
9.  Trade Journal.
10. Performance Attribution.
11. Feedback and Research Task Generator.

## Execution workflow

``` text
Approved Strategy Signal
          |
Verify Strategy Permission
          |
Check Data Freshness
          |
Check Market Regime Constraints
          |
Check Portfolio and Risk Limits
          |
Calculate Position Size
          |
Pre-Trade Risk Approval
          |
Submit Order
          |
Reconcile Exchange State
          |
Monitor Position
          |
Record Outcome and Costs
          |
Create Research Feedback
```

## How to use it

Start in paper mode:

1.  Receive signals from approved candidates.
2.  Simulate realistic order execution.
3.  Track fees, slippage, funding, and latency assumptions.
4.  Reconcile simulated positions.
5.  Compare expected and observed performance.
6.  Create research tasks when execution or strategy performance
    deviates.

Live mode must remain disabled until explicit human authorization and
all deployment gates pass.

## Main outputs

-   `ExecutionRequest`
-   `OrderRecord`
-   `PositionSnapshot`
-   `TradeOutcome`
-   `ExecutionQualityReport`
-   `StrategyHealthReport`
-   `ResearchFeedbackTask`

## Acceptance criteria

-   Idempotent order submission.
-   Safe retry and timeout handling.
-   Exchange state reconciliation.
-   No order without strategy permission and risk approval.
-   Complete audit trail.
-   Emergency stop and recovery tests.
-   Paper/live environment separation.
-   Secrets are stored securely and never logged.
-   API keys use least privilege; withdrawals are disabled.

------------------------------------------------------------------------

# 13. Shared Data Contracts

Define shared schemas before implementing engine integrations. Use JSON
Schema, TypeScript types, and Python models generated or validated from
the same canonical contract definitions.

Initial contracts:

  Contract                  Producer    Consumers
  ------------------------- ----------- ----------------------
  `MarketSnapshot`          Engine 01   03, 04, 05
  `MarketDataReference`     Engine 01   03, 04, 05, 06
  `DataQualityReport`       Engine 01   All relevant engines
  `NewsEvent`               Engine 02   03, 04
  `EconomicCalendarEvent`   Engine 02   03, 04, 07
  `EventImpactAssessment`   Engine 02   03
  `ResearchQuestion`        Engine 03   03, 05
  `ResearchFinding`         Engine 03   04, 05
  `MarketRegime`            Engine 04   03, 05, 07
  `StrategySpecification`   Engine 05   06
  `StrategySignal`          Engine 05   06, 07
  `ValidationReport`        Engine 06   05, 07
  `TradingPermission`       Engine 06   07
  `TradeOutcome`            Engine 07   03, 05, 06

Every contract must include an appropriate schema version, timestamps,
asset/venue/timeframe context where applicable, and provenance
references.

------------------------------------------------------------------------

# 14. Initial Database Design

Use PostgreSQL for relational records and Parquet for large historical
datasets.

Suggested PostgreSQL tables:

## Market data metadata

-   `exchanges`
-   `instruments`
-   `data_sources`
-   `dataset_versions`
-   `ingestion_jobs`
-   `data_quality_reports`
-   `feature_definitions`

## News and events

-   `news_sources`
-   `news_articles`
-   `news_events`
-   `news_event_articles`
-   `event_assets`
-   `economic_calendar_events`
-   `event_verifications`
-   `event_impact_assessments`
-   `event_studies`

## Research

-   `research_questions`
-   `hypotheses`
-   `experiments`
-   `experiment_runs`
-   `experiment_metrics`
-   `research_findings`
-   `research_critiques`
-   `research_artifacts`

## Regimes

-   `regime_models`
-   `regime_observations`
-   `regime_transitions`

## Strategies and validation

-   `strategies`
-   `strategy_versions`
-   `strategy_parameters`
-   `strategy_signals`
-   `backtest_runs`
-   `validation_runs`
-   `validation_metrics`
-   `strategy_approvals`
-   `risk_policies`

## Execution

-   `execution_requests`
-   `orders`
-   `fills`
-   `positions`
-   `trade_outcomes`
-   `execution_events`
-   `strategy_health_reports`
-   `audit_logs`

Store high-volume candles, trades, and order-book history in partitioned
Parquet datasets, with metadata and dataset references in PostgreSQL. Do
not force every raw market tick into ordinary relational tables.

------------------------------------------------------------------------

# 15. AI Agent Responsibilities

Use agents as assistants to well-defined workflows. Do not make every
engine an autonomous agent.

  -----------------------------------------------------------------------
  Agent                   Responsibilities        Must not do
  ----------------------- ----------------------- -----------------------
  Market Analyst          Explain market          Invent missing market
                          measurements and        data
                          unusual behavior        

  News Analyst            Summarize sourced       Treat rumors as
                          events and identify     verified facts
                          uncertainty             

  Fundamental Analyst     Explain possible event  Claim direction is
                          transmission mechanisms certain

  Quant Researcher        Propose hypotheses and  Declare its own
                          draft experiments       hypothesis proven

  Research Critic         Challenge methods,      Modify results without
                          leakage, and            traceability
                          conclusions             

  Risk Analyst            Explain risk reports    Override deterministic
                          and identify concerns   risk rules

  Report Writer           Produce daily and       Alter underlying
                          weekly reports          measurements
  -----------------------------------------------------------------------

## Claude workflow

Claude should receive structured context:

-   Research task.
-   Dataset references.
-   Schema definitions.
-   Feature definitions.
-   Relevant previous findings.
-   Constraints and expected output schema.

Claude should return structured proposals or reports. Python or
TypeScript services perform calculations and validate schemas.

All generated code must pass review, tests, and reproducibility checks
before entering production.

------------------------------------------------------------------------

# 16. Dashboard and User Workflows

Build the dashboard after the core data contracts and first reliable
APIs exist.

Suggested sections:

1.  **Overview**
    -   BTC market snapshot.
    -   Current regime.
    -   Data health.
    -   Important news.
    -   Upcoming economic events.
2.  **Market Intelligence**
    -   Price and volume.
    -   Volatility.
    -   Order book and liquidity.
    -   Funding and open interest.
3.  **News Intelligence**
    -   Verified and unverified events.
    -   Source links.
    -   Event timelines.
    -   Economic calendar.
    -   Historical reactions.
4.  **Research Lab**
    -   Research questions.
    -   Active experiments.
    -   Accepted and rejected findings.
    -   AI research reports.
5.  **Market Regimes**
    -   Current regime.
    -   Historical transitions.
    -   Regime statistics.
6.  **Strategy Lab**
    -   Strategy specifications.
    -   Backtest results.
    -   Versions and parameters.
    -   Candidate status.
7.  **Validation & Risk**
    -   Validation gates.
    -   Drawdowns.
    -   Risk policy.
    -   Approval history.
8.  **Execution**
    -   Paper positions.
    -   Orders and fills.
    -   Trade journal.
    -   Strategy health.
    -   Kill switch status.

------------------------------------------------------------------------

# 17. Operating Workflows

## Daily workflow

1.  Validate market data ingestion.
2.  Update news and economic event feeds.
3.  Generate market snapshots.
4.  Classify market regimes.
5.  Produce a sourced market briefing.
6.  Review unusual observations.
7.  Check active research experiments.
8.  Monitor paper positions and system health.

## Weekly research workflow

1.  Review important events and market reactions.
2.  Review accepted, rejected, and inconclusive hypotheses.
3.  Investigate regime changes.
4.  Review strategy experiments.
5.  Review validation results.
6.  Examine execution quality.
7.  Prioritize next week's research questions.

## Monthly review

1.  Audit data quality.
2.  Review research reproducibility.
3.  Review strategy performance by regime.
4.  Check for strategy degradation.
5.  Review risk and operational incidents.
6.  Retire or pause strategies when criteria require it.
7.  Update research priorities.

------------------------------------------------------------------------

# 18. Six-Month Development Roadmap

The dates are planning estimates, not deadlines. Quality and validation
take priority.

## Month 1 --- Data foundation

-   Create monorepo.
-   Define shared contracts.
-   Set up PostgreSQL and Parquet.
-   Implement historical BTC OHLCV ingestion.
-   Implement 1H and 4H pipelines.
-   Implement data quality monitoring.
-   Add Binance WebSocket collection.
-   Begin news and economic calendar ingestion.

**Deliverable:** Reliable BTC data foundation and basic event ingestion.

## Month 2 --- Market understanding

-   Implement market metrics.
-   Build research question and hypothesis records.
-   Create statistical research notebooks.
-   Build baseline regime classifier.
-   Build daily market intelligence report.
-   Create historical data references.

**Deliverable:** Market Intelligence and initial Market Research
capabilities.

## Month 3 --- AI research integration

-   Integrate Claude into controlled research workflows.
-   Build news analysis.
-   Build quant research assistant.
-   Build research critic.
-   Add knowledge base retrieval.
-   Save all prompts, outputs, sources, and experiment references.

**Deliverable:** AI-assisted research workflow.

## Month 4 --- Strategy research

-   Implement strategy specifications.
-   Build deterministic signal interfaces.
-   Implement baseline backtesting.
-   Model realistic fees, funding, and slippage.
-   Track parameters and experiment versions.
-   Develop initial strategy candidates.

**Deliverable:** Strategy research laboratory.

## Month 5 --- Validation and paper trading

-   Implement out-of-sample and walk-forward validation.
-   Add robustness and sensitivity testing.
-   Implement deterministic risk policies.
-   Implement paper execution.
-   Add trade journal and reconciliation.
-   Monitor strategy health.

**Deliverable:** Validated candidates and paper trading.

## Month 6 --- Controlled production readiness

-   Audit system reliability.
-   Test emergency shutdown.
-   Verify exchange permissions and secrets handling.
-   Review paper trading evidence.
-   Add human approval workflow.
-   Enable controlled live trading only if all criteria pass.

**Deliverable:** Production-ready system, with live execution still
subject to explicit approval.

------------------------------------------------------------------------

# 19. First 30-Day Checklist

## Week 1 --- Project foundation

-   [ ] Create monorepo and package structure.
-   [ ] Establish TypeScript and Python tooling.
-   [ ] Define initial shared contracts.
-   [ ] Set up PostgreSQL.
-   [ ] Set up Parquet dataset storage.
-   [ ] Implement Binance historical OHLCV ingestion.
-   [ ] Add tests for candle timestamps and gaps.

## Week 2 --- Market data

-   [ ] Implement WebSocket collector.
-   [ ] Collect trades.
-   [ ] Collect order-book snapshots.
-   [ ] Collect funding rates.
-   [ ] Collect open interest.
-   [ ] Implement market metrics.
-   [ ] Implement data quality reports.

## Week 3 --- News intelligence

-   [ ] Implement source adapters.
-   [ ] Collect official-source announcements.
-   [ ] Add crypto news feeds.
-   [ ] Implement article deduplication.
-   [ ] Implement event classification.
-   [ ] Add economic calendar.
-   [ ] Preserve publication and discovery timestamps.

## Week 4 --- First intelligence experience

-   [ ] Build market snapshot API.
-   [ ] Build news and event API.
-   [ ] Build daily market report.
-   [ ] Integrate Claude for sourced summaries.
-   [ ] Build basic dashboard overview.
-   [ ] Document known data limitations.

------------------------------------------------------------------------

# 20. Definition of Done for the Whole Project

The platform is not complete just because all seven folders or engines
exist.

It should demonstrate that it can:

1.  Collect reliable, reproducible market data.
2.  Preserve sourced and timestamped news events.
3.  Explain market behavior using measurable evidence.
4.  Generate falsifiable research hypotheses.
5.  Run reproducible statistical experiments.
6.  Identify market regimes without future information.
7.  Produce deterministic strategy specifications.
8.  Validate strategies on unseen data.
9.  Model realistic trading costs.
10. Enforce risk rules independently of AI.
11. Paper trade and reconcile outcomes.
12. Maintain a searchable history of findings and failures.

A strategy is not considered successful merely because its backtest is
profitable. It must survive appropriate validation and realistic paper
trading before live eligibility.

------------------------------------------------------------------------

# 21. Instructions for Claude --- How to Build This Project

Use this section as the standing implementation instruction when working
on the repository.

## Role

Act as a senior quantitative developer, software architect, data
engineer, and research engineer.

Your job is to implement the AI Quant Research & Trading Lab
incrementally, following this master plan.

## Mandatory development rules

1.  Read the existing repository before changing anything.
2.  Inspect current code, dependencies, scripts, and documentation.
3.  Do not replace working architecture without a clear reason.
4.  Follow the shared contracts and engine boundaries.
5.  Keep market calculations deterministic and testable.
6.  Never fabricate exchange data, news, experiment results, or
    performance.
7.  Never use future information in historical research.
8.  Include realistic fees, funding, and slippage in strategy
    evaluation.
9.  Write unit and integration tests for every meaningful module.
10. Add migrations for database changes.
11. Document configuration and operational requirements.
12. Use secure secret management; never commit credentials.
13. Keep live trading disabled unless explicitly authorized.
14. Do not add unnecessary infrastructure or dependencies.
15. Record important architecture decisions.
16. Preserve failed experiments and their results.
17. Do not mark a task complete unless tests and acceptance criteria
    pass.

## Required workflow for each engine

For every engine, follow these steps:

### Step 1 --- Inspect

-   Read the master plan.
-   Inspect repository structure.
-   Identify existing reusable code.
-   Identify dependencies and integration points.
-   List assumptions and missing requirements.

### Step 2 --- Design

Produce:

-   Engine responsibility and boundaries.
-   Component/module design.
-   Data flow.
-   Input and output contracts.
-   Database changes.
-   Failure and recovery behavior.
-   Security and observability requirements.
-   Test plan.

Do not begin a large implementation until the design is clear.

### Step 3 --- Implement incrementally

-   Build the smallest useful vertical slice.
-   Use typed interfaces and validation.
-   Keep business logic separate from API and infrastructure code.
-   Add migrations and configuration.
-   Implement structured logging and error handling.
-   Avoid unnecessary abstractions.

### Step 4 --- Test

Run:

-   Unit tests.
-   Integration tests.
-   Data quality tests.
-   Failure and recovery tests where relevant.
-   Type checking and linting.
-   Relevant existing repository tests.

Do not hide, skip, or weaken failing tests to claim success.

### Step 5 --- Document

Update:

-   Engine README.
-   Setup and configuration.
-   API and contract documentation.
-   Database schema.
-   Test instructions.
-   Operational limitations.
-   Architecture decision records when needed.

### Step 6 --- Report

At the end of each implementation task, report:

1.  What was implemented.
2.  Files created or changed.
3.  Architectural decisions.
4.  Tests executed and results.
5.  Known limitations.
6.  Remaining work.
7.  Recommended next task.

## Claude must not implement everything in one pass

Work engine by engine, in dependency order:

1.  Shared contracts and project foundation.
2.  Engine 01 --- Market Intelligence.
3.  Engine 02 --- News & Event Intelligence.
4.  Engine 03 --- Market Research.
5.  Engine 04 --- Market Regime.
6.  Engine 05 --- Strategy Research.
7.  Engine 06 --- Validation & Risk.
8.  Engine 07 --- Execution & Learning.
9.  Dashboard and end-to-end integration.

Some foundational dashboard work can happen earlier if it helps verify
data ingestion, but do not let UI work delay reliable data and research
infrastructure.

For each engine, finish its design, implementation, tests,
documentation, and acceptance criteria before moving to the next major
engine. Shared contracts may evolve, but changes must be versioned and
tested.

## First task to give Claude

Start by inspecting the repository and implementing only the project
foundation and shared contracts.

Do not implement all seven engines yet.

Return:

-   Current repository assessment.
-   Proposed final folder structure.
-   Initial architecture decisions.
-   Shared contract definitions.
-   Initial database migration plan.
-   Development and test commands.
-   A small, working foundation with tests.

Wait for review before starting Engine 01.

------------------------------------------------------------------------

# 22. Final Guiding Principle

The long-term competitive advantage should not be the number of AI
agents or the complexity of the trading bot.

It should be the accumulated research knowledge:

-   What the market did.
-   What information was available at the time.
-   What hypothesis was tested.
-   What the data showed.
-   What failed.
-   What survived validation.
-   Under which conditions a strategy worked or stopped working.

Build a system that becomes better informed through reproducible
research---not a system that becomes more confident simply because an AI
model generated a convincing explanation.

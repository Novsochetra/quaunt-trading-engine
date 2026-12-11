# Engine 05 - Strategy Research (`quantlab.strategy`, `quantlab.sim`)

Master plan §10 (+ §5 integrity/reproducibility/look-ahead, §11 validation metrics, §12 paper
needs), ADR 0006 (in-house backtester, no VectorBT). Contracts: `strategy_specification`,
`strategy_signal`, `backtest_request`, `strategy_candidate`, `trade_outcome`, `common`.

## 1. Responsibility and boundaries

Turn research findings into explicit, versioned, deterministic strategies; run reproducible
exploratory backtests with fees, slippage and funding; record every parameter variation; and hand
candidates to Engine 06. Engine 05 **never approves anything**: it registers versions only at stage
`research_candidate` and may request only `exploratory_backtest` or `methodology_review` from
Engine 06.

* `quantlab.sim` - shared, engine-agnostic simulation core (instrument filters, cost model, fill
  rules, Decimal portfolio, event-driven simulator, performance metrics). Imports only `common`,
  `contracts`, numpy (`tests/architecture`). Reused by Engine 06 (cost stress, walk-forward) and
  Engine 07 (paper fills).
* `quantlab.strategy` - specs, registry, features, signals, backtests, parameter research,
  candidates, reports, CLI. Imports `market` (loader, metrics, grids), `regime` (rules
  classifier), `research`, `sim`, `common`, `contracts`; never `ai`.
* Out of scope: validation/promotion (Engine 06), execution (Engine 07), event-driven (news)
  strategy family (no strategy built yet; the plan's family list is a candidate list), automated
  idea generation (Module 1 is the manual "draft a spec" step: specs are JSON files under
  `strategy/specs/`).

## 2. Module design

| Module | Content |
|---|---|
| `sim/instrument.py` | `InstrumentSpec` (tick, lot, min qty, min notional, perpetual, shortable), `round_price`, `round_qty` (toward zero), `is_tradeable`; `BTCUSDT_SPOT`, `BTCUSDT_PERP`, `instrument_spec(id)`; `to_decimal`, `decimal_str`. |
| `sim/costs.py` | `CostModel` (taker/maker bps, slippage model `fixed_bps` / `volatility_scaled` / `spread_plus_impact`, `include_funding`, `SlippageParams`), `from_assumptions`/`assumptions` (contract `CostAssumptions` round trip), `fee`, `slippage(notional, MarketContext)`, `slipped_price` (tick-rounded against the trader), `funding_payment`. |
| `sim/fills.py` | `Bar` (validated OHLC), `Order` (market / limit / stop_market; entry / exit / stop_loss / take_profit; reduce_only), `Fill`, `stop_reference`, `limit_reference`, `stop_and_target_resolution`. |
| `sim/portfolio.py` | `Portfolio` (Decimal cash, position, cumulative fees/slippage/funding/traded notional; add, reduce, reversal = two trades), `TradeRecord` (gross, fees, slippage, funding, net, holding bars, exit reason, signal/order ids). |
| `sim/simulator.py` | `Simulator.submit/cancel/process_bar/liquidate_at_close/equity_curve`, `FundingEvent`, `FundingSchedule`, `EquityPoint`, `SimulationError`, stats (slippage fallbacks, rejected orders). |
| `sim/metrics.py` | `performance_metrics`, `metrics_from_simulator`, `bars_per_year`, `bar_returns`, `sharpe_ratio`, `sortino_ratio`, `max_drawdown`. |
| `strategy/base.py` | `Decision`, `PositionView`, `Row`, `StrategyImpl` protocol (`required_params`, `signal_features`, `features`, `decide`), `RegimeGate`, `max_holding_exit`, typed param getters. |
| `strategy/features.py` | Point-in-time strategy features `strat_*@1` (EMA, ROC, Bollinger z, Donchian high/low over the *previous* n bars, 4h context trend, volatility-target exposure), `base_frame` (candles + Engine 01 metrics + last *closed* context bar via backward as-of join + regime label), `register_strategy_features`. |
| `strategy/library.py` | `RegimeAwareTrend` (BTC-001), `BollingerMeanReversion` (BTC-002), `DonchianBreakout` (BTC-003), `TimeSeriesMomentum` (BTC-004), `BuyAndHold` (BENCH-001). |
| `strategy/specs/*.json` | Full `StrategySpecification` documents for the five strategies. |
| `strategy/spec.py` | Validation (`validate_spec`), semver, `load_impl` (only `quantlab.strategy.*` code refs), `effective_params`, `params_hash`, `semantic_hash`, `builtin_spec`, `spec_from_document` (fills code commit + provenance). |
| `strategy/registry.py` | `register` (idempotent, immutable), `get_spec`, `require_spec`, `latest_version`, `list_versions`, `derive_version` (parent + reason + per-parameter rationale), `reject_version`, `rejections`, `parse_actor`. |
| `strategy/data.py` | `StrategyData`, `load_strategy_data` (Engine 01 loader, dataset refs + hashes, optional pinned versions, 4h context, funding, Engine 04 regime). |
| `strategy/signals.py` | `signal_identity` (deterministic id + idempotency key), `signal_from_record`, `latest_signal` (Engine 07 entry point), `store_signal`. |
| `strategy/backtest.py` | `run_backtest(spec, data, start, end, engine=...)` with `event_driven` (uses `sim.Simulator`) and `vectorized` (float O(n) pass) engines; `BacktestResult`. |
| `strategy/runs.py` | `execute(conn, store, BacktestRequest, ...)` -> stored run (DB row, equity + trades Parquet via `DatasetStore`, `TradeOutcome`s, signals); `get_run`, `list_runs`, `load_equity`, `load_trade_outcomes`, `regime_breakdown`. |
| `strategy/search.py` | `grid_points`, `random_points` (seeded), `run_search` (every trial recorded, never adopts), `parameter_trial_count`, `adopt_parameters` (explicit human/AI action creating a new version). |
| `strategy/candidates.py` | `create_candidate` (`StrategyCandidate`, stages limited, benchmarks refused), `rank_score`, `list_candidates`. |
| `strategy/report.py` | `render_report` - markdown: performance, gross vs net cost table, caveats, per-regime tables, parameters with rationale, rejected versions, candidates. |
| `strategy/cli.py` | `quantlab strategy ...` (§9). |

## 3. Data flow

```text
spec JSON --validate--> strategy_versions / strategy_parameters (+ contract_records, audit)
                                        |
BacktestRequest -> load_strategy_data (Engine 01 loader as-of end: 1h candles, 4h context,
                   funding; dataset_id@version + content hash recorded)
                -> Engine 04 classify_candles (rules model) on full history -> regime_label
                -> base_frame + strategy features (closed bars only)
                -> decide() at bar t close -> RegimeGate -> order for bar t+1 open
                -> Simulator (funding -> market orders at open -> stops/limits -> mark at close)
                -> metrics, equity curve, TradeOutcome(mode=backtest), StrategySignal records
                -> backtest_runs row + Parquet artifacts (DatasetStore) + strategy_signals
param-search    -> parameter_searches + parameter_trials (each trial: params, hash, metrics, error)
candidate       -> strategy_candidates + StrategyCandidate contract (to Engine 06)
```

Timing contract: a decision uses only bars whose `close_time <= t` (1h bar t, last 4h bar
closed at or before t's close, regime label of bar t). Orders execute at bar t+1 **open**
(market) or later intrabar (stop / take-profit). Stops placed on entry are live from the entry bar.

## 4. Simulation rules (`quantlab.sim`)

* **Accounting** in `Decimal`; equity = cash + qty x mark (close). Identity per run and per trade:
  `gross = net + fees + slippage + funding` (property-tested with random order flow).
* **Market orders** fill at the next bar's open +/- slippage (tick-rounded against the trader),
  taker fee. **Stop-market**: gap through -> fill at open; touched -> stop price; slippage applied.
  **Limit / take-profit**: requires strict trade-through, maker fee; take-profits created by an
  intrabar fill become eligible from the next bar. **Stop and take-profit in the same bar -> stop
  (worst case).** Intrabar fills are stamped at the bar's `close_time` (no intrabar path known).
* **Funding** (perpetuals only): applied at the open of the bar containing the funding timestamp,
  before that bar's fills, on notional at bar open; longs pay when rate > 0, shorts receive.
  Real Binance funding rates from Engine 01. An entry filled at that open is not charged.
* **Instrument filters**: quantities rounded down to lot, orders under min qty / min notional are
  rejected and counted; spot shorts refused.
* **Slippage** (`volatility_scaled`, default): `base_bps + vol_coeff x ATR(14)%` in bps of the
  **decision bar** (vol_coeff 0.02, base 2 bps). `spread_plus_impact`: `base + impact_coeff x
  ATR_bps x sqrt(notional / bar quote volume)`. All are uncalibrated assumptions recorded with
  every run; Engine 06 owns cost stress.
* **Metrics** (§11): total/net/gross return, CAGR, annualised vol, Sharpe and Sortino (rf = 0,
  `B = 365 x 86400 / bar_seconds`, 8760 for 1h; Sortino downside deviation over all bars), max
  drawdown (initial capital counts as a peak), Calmar, profit factor, win rate, avg win / avg loss
  / expectancy (quote), number of trades, avg holding bars, exposure (share of bars in market),
  turnover (traded notional / mean equity), fees, slippage, funding. Undefined values are `null`.

## 5. Strategies (all parameters are conventional defaults, none optimised)

Every threshold has a rationale in the spec; `research_ref` is null because no Engine 03 finding
backs a value yet (stated as "conventional default, not optimized" / "not fitted").

* **BTC-001 Regime-Aware Trend Following** (BTCUSDT perp 1h, context 4h). Long when EMA20 >
  EMA50 (1h), 4h close > SMA50(4h) of the last closed 4h bar, 24h ROC > 0 and Engine 04 label
  `bullish_*` (rules L1-L4); short symmetric with `bearish_*` (S1-S4). Exit on EMA cross back
  (X1), 4h context flip (X2), 2 x ATR(14) stop, 168-bar max holding. Size = min(1, 0.20 /
  realized_vol_168) of equity. 24-bar re-entry cooldown after a stop-loss. Regime gate: allowed
  `bullish_*`, `bearish_*`; blocked `sideways_*`, `unknown` (entries only, exits never blocked).
* **BTC-002 Bollinger mean reversion** (20 bars, |z| >= 2 entry, exit at z = 0, 3 x ATR stop,
  48 bars max). **BTC-003 Donchian breakout** (20-bar entry channel, 10-bar exit channel, 2 x ATR
  stop). **BTC-004 time-series momentum** (sign of 168-bar return, always in market).
  **BENCH-001 buy and hold** (family `benchmark`, 1x equity, never a candidate).

## 6. Contracts in / out

* In: `CostAssumptions`, `DatasetRef`/dataset versions (Engine 01), `MarketRegime` labels
  (Engine 04 classifier, computed in process from the same datasets), `BacktestRequest`.
* Out: `StrategySpecification` (published per registered version), `StrategySignal` (backtest:
  stored in `strategy_signals`; paper/live via `latest_signal` + `store_signal`, also published),
  `TradeOutcome` (mode `backtest`, in the trades Parquet), `StrategyCandidate`,
  `FeatureDefinition`s `strat_*@1`.
* Contract change: `strategy_specification` `family` enum gained `"benchmark"` (additive,
  `schema_version` stays 1.0.0); `pnpm contracts:gen` regenerated TS and Python models.

## 7. Database (`db/migrations/0500_strategy_research.sql`)

| Table | Purpose |
|---|---|
| `strategies` | One row per strategy id (name, family, instrument). |
| `strategy_versions` | Immutable spec versions: full document, semantic hash, code ref/commit, parent version + change reason (required for derived versions), `registered_stage` CHECK = `research_candidate`, actor. |
| `strategy_parameters` | One row per parameter per version: value, type, rationale, research ref. |
| `strategy_version_rejections` | Research rejections with reason and evidence runs (versions are never deleted). |
| `backtest_runs` | Request, engine, window, dataset refs + hashes, code commit, params + hash, costs, seed, metrics, diagnostics, artifact dataset ids (equity, trades), purpose, status (`succeeded`/`failed` with error). |
| `strategy_signals` | Signals with UNIQUE idempotency key, run id, mode. |
| `parameter_searches` / `parameter_trials` | Search definition (space, method, seed, objective) and every trial (params, hash, metrics or error, run id). |
| `strategy_candidates` | Candidates; `requested_stage` CHECK in (`exploratory_backtest`, `methodology_review`). |

Append-only triggers forbid UPDATE/DELETE on versions, parameters, rejections, runs, signals,
trials and candidates. Engine 05 never writes approval tables (source-scanned by a test).

## 8. Failure handling and recovery

* Invalid spec / override / actor -> `SpecValidationError` / `ValueError`, nothing written.
* Re-registering an identical version is a no-op; a different document under an existing version
  raises `ImmutableVersionError` (DB triggers enforce the same).
* A failing backtest is rolled back to a savepoint, recorded as `status='failed'` with the error,
  and `BacktestRunFailedError` is raised (CLI exit 1). Failed search trials are recorded and the
  search continues.
* Missing regime model or classifier error -> labels `unknown` (gate blocks entries) and
  `diagnostics.regime_unavailable` set. Funding data ending before the window end ->
  `diagnostics.funding_gap_warning` and a report caveat (no funding invented).
* Data gaps: features are computed per contiguous segment; missing bars yield `hold`
  ("features unavailable"), never forward-filled prices.
* Reproducibility: dataset versions can be pinned; identical inputs give identical run metrics,
  ids of signals and trades (tested).

## 9. Usage (CLI)

```bash
uv run quantlab strategy register --builtin all --actor human:alice
uv run quantlab strategy list
uv run quantlab strategy backtest --strategy BTC-001 --version 1.0.0 \
    --start 2023-04-01 --end 2026-12-01 --engine event_driven --purpose report
uv run quantlab strategy backtest --strategy BTC-001 --version 1.0.0 --start 2023-04-01 \
    --end 2026-12-01 --slippage-model fixed_bps --slippage-bps 5        # cost sensitivity
uv run quantlab strategy param-search --strategy BTC-003 --version 1.0.0 \
    --param entry_bars=10,20,40 --param exit_bars=5,10 --method grid \
    --start 2023-04-01 --end 2025-01-01                                # records, never adopts
uv run quantlab strategy adopt-params --strategy BTC-003 --search-id ps_... --from 1.0.0 \
    --to 1.1.0 --set entry_bars=40 --reason "..." --actor human:alice
uv run quantlab strategy derive --strategy BTC-001 --from 1.0.0 --to 1.1.0 \
    --set atr_stop_mult=3 --reason "..." --rationale "..." --research-ref rf_...
uv run quantlab strategy reject --strategy BTC-002 --version 1.0.0 --reason "..." --runs bt_...
uv run quantlab strategy candidate --strategy BTC-001 --version 1.0.0 --runs bt_... \
    --stage exploratory_backtest
uv run quantlab strategy report --runs bt_a,bt_b --out report.md
uv run quantlab strategy signal --strategy BTC-001 --version 1.0.0     # latest closed bar
uv run quantlab strategy register-features
```

Exit codes: 0 success, 1 run/validation failure, 2 usage error.

## 10. Real-data exploratory results (in-sample, not evidence of an edge)

Dev DB, BTCUSDT USD-M perpetual 1h (Engine 01 Binance Vision archives), 4h context, real funding.
Window `[2023-04-01, 2026-12-01)`: the first 2023 quarter is warm-up for Engine 04's 2160-bar
volatility percentile, and funding data ends 2026-11-30 16:00 UTC. Capital 100,000 USDT, costs
from the spec (taker 5 bps, maker 2 bps, volatility-scaled slippage 2 bps + 0.02 x ATR%,
funding on), event-driven engine, actor `ai:claude-engine05`, 1 parameter set per strategy.
Sanity check: perp open 28,454.8 -> last close 59,586.7 (+109.4%) matches BENCH-001 gross
+109.6%; 4020 funding events, mean rate 6.47e-5 per 8h.

| run | strategy | net | gross | Sharpe | max DD | trades | fees | slippage | funding |
|---|---|---|---|---|---|---|---|---|---|
| `bt_2cf92bc62a3945d9a7b6f17128231741` | BTC-001 | +15.89% | +36.72% | 0.38 | 19.1% | 211 | 11,235 | 7,598 | 1,993 |
| `bt_c98e7e6bbc29433eb66bae7bb3d4cbbb` | BTC-001 (vectorized) | +15.90% | +36.72% | 0.38 | 19.1% | 211 | 11,243 | 7,584 | 1,994 |
| `bt_9d64aa8aff8746feae08338dfd48dd3a` | BTC-001 (fixed 5 bps slip) | +12.38% | +36.67% | 0.31 | 19.8% | 211 | 11,124 | 11,144 | 2,016 |
| `bt_c354216b5ee44926b791e7929ede77bd` | BTC-002 | -96.69% | -22.07% | -2.59 | 97.1% | 1629 | 45,427 | 29,637 | -446 |
| `bt_d4dc0d53067a4ea7a3bdc8b7400aa838` | BTC-003 | -82.80% | -14.23% | -1.16 | 85.1% | 950 | 40,601 | 26,860 | 1,106 |
| `bt_7d5994664775435db190b72942fe7fe7` | BTC-004 | -68.39% | +8.88% | -0.52 | 76.2% | 838 | 43,635 | 28,780 | 4,856 |
| `bt_da04aa58096a49ffa1cb388467b8c2d1` | BENCH-001 | +46.54% | +109.58% | 0.46 | 65.9% | 1 | 155 | 120 | 62,768 |

(PnL columns in USDT; gross = price PnL before fees, slippage and funding. Funding negative =
received.)

Honest reading:

* Only BTC-001 is net positive: CAGR 4.1%, Sharpe 0.38, profit factor 1.13, 20.9% win rate,
  exposure 27.5%. Costs ate 57% of its gross PnL. It underperformed buy-and-hold in net return
  (+15.9% vs +46.5%) and Sharpe (0.38 vs 0.46) but with a 19% instead of 66% drawdown. Per regime,
  almost all of its return came from `bullish_high_vol` bars (+28%); it lost in both low-vol trend
  regimes. With a 5 bps fixed slippage stress net falls to +12.4%.
* The three baselines are destroyed by costs: BTC-002 and BTC-003 lose even gross; BTC-004 is
  +8.9% gross but -68% net after ~1,600x turnover. 1h-bar strategies with hundreds of round trips
  need a large per-trade edge to survive 14+ bps round-trip costs.
* Buy-and-hold paid 62,768 USDT of funding (more than half its gross PnL): funding is a first-order
  cost for long perpetual exposure in this period.
* All results are one in-sample path over ~3.7 years with untuned defaults; no walk-forward,
  out-of-sample or multiple-testing validation was done (Engine 06). No candidate was submitted
  and no parameters were tuned on this sample.

Event-driven vs vectorized on real data: identical trade count, net return difference 1e-4
(exchange lot/tick rounding exists only in the event-driven engine).

## 11. Security and observability

* Actors must be `human:<id>`, `system:<id>` or `ai:<id>`; registrations, derivations,
  rejections and candidates write `audit_log` entries via `contract_store`; searches and
  trials are recorded in their own append-only tables with the actor.
* Code references are restricted to `quantlab.strategy.*` (no arbitrary import from a spec).
* Every run stores the code commit (`-dirty` when the tree is dirty), dataset ids/versions/hashes,
  params hash, cost assumptions incl. slippage parameters, seed and diagnostics (blocked decisions,
  slippage fallbacks, rejected orders, funding coverage, regime model / availability).
* No secrets used; no network access at runtime (data via Engine 01 store only).

## 12. Test plan

`python/tests/sim` (33 tests, unit + hypothesis property tests) and `python/tests/strategy`
(unit + `@pytest.mark.integration` DB tests using the `db`/`database_url` fixtures and a
savepoint-wrapped `tdb` fixture). All market data in tests is **synthetic** (seeded GBM in
`tests/strategy/synthetic.py`, hand-built bars in `tests/sim/helpers.py`); no network.

## 13. Known limitations

* `BTCUSDT_PERP` filters (tick 0.10, lot 0.001, min notional 100) are assumptions: the futures
  exchangeInfo endpoint (fapi) is blocked. Spot filters were read from data-api.binance.vision.
* Funding uses bar-open price, not the exchange mark price; funding for the current, not yet
  archived month is unavailable (run windows should end at funding coverage; a warning is raised).
* Slippage coefficients are uncalibrated; no order-book or latency model; no partial fills; one
  action per bar; intrabar order of stop/target unknown (worst case assumed).
* Vectorized engine is a fast float approximation (no lot/tick rounding) for parameter search;
  reported runs use the event-driven engine.
* Engine 04 labels need a long warm-up (2160 bars); short windows are mostly `unknown`, so
  regime-gated strategies trade little on them.
* No research findings (`research_ref`) back any parameter yet; Module 1 (idea generation) is
  manual; no event/news strategy family yet.
* Margin, liquidation and leverage limits are not modelled (all strategies use <= 1x).

## 14. Acceptance checklist (§10)

| Criterion | Evidence |
|---|---|
| Strategy rules are deterministic and documented | §5, specs with per-rule ids and rationales; `test_deterministic_and_window_independent_of_later_data`, `test_builtin_specs_valid_and_every_parameter_has_rationale`, `test_empty_rationale_rejected_by_contract`, `test_missing_required_parameter_and_inconsistencies_refused` |
| Every result is tied to a code and parameter version | `test_execute_stores_run_artifacts_and_signals`, `test_loader_integration_records_dataset_refs`, `test_overrides_and_hashes`, `test_register_idempotent_and_published`, `test_versions_are_immutable`, `test_new_version_requires_parent_and_reason`, `test_derived_version_needs_reason_and_higher_semver` |
| Fees, slippage and funding are modelled | `test_fees_taker_maker_and_rebate`, `test_fixed_slippage_price_direction_and_tick_rounding`, `test_volatility_scaled_slippage_uses_decision_time_atr`, `test_spread_plus_impact_square_root_law`, `test_funding_sign_longs_pay_when_positive`, `test_round_trip_accounting_with_costs_and_funding`, `test_funding_short_receives_and_not_charged_when_flat_or_entering_at_funding_open`, `test_costs_reduce_returns_and_reconcile`, `test_funding_toggle_and_sign`, `test_zero_costs_gross_equals_net`, `test_property_identities_random_order_flow`; real-run cost table §10 |
| No future candle data is used | `test_features_and_decisions_unchanged_by_future_bars`, `test_context_uses_last_closed_4h_bar_only`, `test_next_bar_execution`, `test_latest_signal_uses_only_closed_bars`, `test_market_order_fills_at_next_bar_open_with_slippage`, `test_both_stop_and_take_profit_in_one_bar_stop_wins`, `test_gap_through_stop_fills_at_open` |
| Parameter searches are recorded | `test_param_search_records_every_trial_and_never_adopts` (grid + seeded random, failed trials recorded, no adoption; explicit `adopt_parameters` creates a new version citing the search) |
| The strategy cannot self-approve for execution | `test_registration_stage_must_be_research_candidate`, `test_strategy_cannot_self_approve`, `test_engine05_source_never_writes_approvals`, `test_candidate_report_and_signal_storage`; DB CHECK constraints on `registered_stage` and `requested_stage` |
| Rejected versions preserved | `test_rejected_version_is_preserved` |
| Vectorized and event-driven engines agree | `test_agree_with_exchange_rounding`, `test_agree_exactly_without_rounding`; real BTC-001 runs in §10 |
| End-to-end CLI | `test_cli_end_to_end`, `test_failed_run_is_recorded` |

# Engine 07 - Execution & Continuous Learning (`quantlab.execution`)

Paper trading (and, only when every gate is satisfied, live trading) of an exact, approved
strategy version; trade journal; reconciliation; attribution; health reports and research
feedback (master plan §12, §11 risk modules, §5.4).

## 1. Responsibility and boundaries

* **In scope:** signal routing from the latest closed bar, permission / freshness / regime
  gates, position sizing, the pre-trade risk guard call, idempotent order management with safe
  retry, a paper venue that reuses the simulation fill/cost model, a gated Binance USD-M live
  adapter skeleton, position reconciliation, the trade journal, performance attribution,
  `ExecutionQualityReport`, `StrategyHealthReport`, `ResearchFeedbackTask`, CLI.
* **Out of scope:** strategy logic (Engine 05 `StrategyImpl` is called as is), risk limits and the
  kill switch (Engine 06 risk, called through `quantlab.risk`), approvals and permissions
  (Engine 06 validation lifecycle - Engine 07 only reads them), AI (never imported).
* **Imports:** `market, regime, strategy, sim, risk, validation` (+ `common`, `contracts`);
  enforced by `tests/architecture/test_boundaries.py`.
* **Fail closed everywhere:** any missing input (permission, approval, policy, data, venue answer)
  means *no new order*. Every order passes `quantlab.risk.assess_and_record` and the database
  refuses orders without an approved, persisted assessment and an unrevoked permission.
* **No real orders.** The live adapter cannot be constructed here (no keys, live disabled,
  `fapi.binance.com` answers HTTP 451) and tests only use an in-process mock transport.

## 2. Module design

| Module | Content |
|---|---|
| `venue.py` | `ExchangeAdapter` protocol, `OrderIntent`, `VenueOrder`, `VenueFill`, `VenueFunding`, `VenueAccount`, `VenueError` (definitive), `VenueTimeoutError` (outcome unknown). |
| `paper.py` | `PaperExchange`: a simulated venue whose state is its own append-only ledger (`paper_venue_ledger`, own connection). `advance(bar)` rebuilds a `quantlab.sim.Simulator` from the ledger and runs `process_bar` - identical fill, cost, stop and funding semantics to the Engine 05 event-driven backtest. Idempotent per client order id and per bar. |
| `live.py` | `BinanceUsdmExchange` skeleton + `assert_live_authorized` / `LiveTradingNotAuthorizedError`; HMAC-SHA256 request signing; keys via `Settings.secret` only, redacted `repr`. |
| `router.py` | `MarketView` (prepared frame from `strategy.backtest.prepare_frame`), `route_signal` (uses `gated_decision` + `signal_identity`, idempotent by strategy + version + params + mode + bar close + session), `check_freshness`, `check_regime`. |
| `permissions.py` | `find_permission` (Engine 06 `lifecycle.list_permissions` + `get_approval`; latest grant authoritative; revocations from the revocation table), `check_grant` (exact version, mode, revoked, validity window, approval stage, human approver for live). |
| `sizing.py` | `size_entry` (backtest rule `round_down_lot(|target| * equity / mark)`, then policy / permission caps, policy lot, min qty / notional - never rounded up), `stop_loss_price`. Decimal only. |
| `journal.py` | Persistence of sessions, requests, orders (Python state machine mirroring the DB trigger), fills, funding, positions, equity, outcomes, events; publishes contracts. |
| `orders.py` | `OrderManager`: deterministic `client_order_id`, idempotent `place`, `send` with timeout-safe retries, `recover` (orders left `new`), `sync` (fills, statuses, venue-created stops, funding), `cancel`. |
| `accounting.py` | `rebuild_account` (journal fills + funding replayed into `sim.Portfolio`), `reconcile`, `position_snapshot`, `trade_outcome`, `position_view`. |
| `engine.py` | `ExecutionEngine.process_bar` - the per-bar workflow (section 3). |
| `reports.py` | `observed_metrics` + attribution, `expected_metrics` (passing `ValidationReport` OOS metrics, else latest event-driven backtest labelled UNVALIDATED), `deviations` (z-scores), `execution_quality_report`, `strategy_health_report`, `feedback_tasks`. |
| `service.py` | `paper_run` (replay), `paper_step` (forward, cron-able), `publish_health_reports` (weekly cumulative), session construction. |
| `cli.py` | `quantlab execution ...` (section 9). |

Key design choices (smallest complete design):

* **The journal is the source of truth; the engine is stateless.** Each cycle rebuilds the
  account from journaled fills/funding. A crash at any point is recovered by re-running the same
  command: every write is idempotent (deterministic ids) and the per-session cursor
  (`last_bar_close_time`) is advanced only at the end of a cycle.
* **Two independent states for reconciliation:** the journal (`orders`/`fills`/`funding_payments`)
  vs the venue's own ledger (`paper_venue_ledger`, written by `PaperExchange` on its own
  connection). They are compared every cycle.
* **Same simulator as the backtest:** paper fills are produced by `quantlab.sim.Simulator`, so a
  paper replay reproduces the event-driven backtest exactly (section 8, consistency test).

## 3. Data flow (one closed bar, one session)

```text
now = bar close + latency (replay) | wall clock (forward)
 0 OrderManager.recover      orders left `new` (crash / unknown timeout): adopt venue state or re-send
 1 PaperExchange.advance     funding in (prev open, open] -> market fills at open +/- slippage ->
                             protective stops (worst case) -> mark      [venue ledger]
 2 OrderManager.sync         fills, statuses, venue-created stop orders, funding -> journal
 3 accounting                rebuild account; reconcile journal vs venue (position, cash, open
                             orders); PositionSnapshot (reconciled flag); equity row; new
                             TradeOutcomes; mismatch => event + session halt (+ kill switch if
                             |qty diff| x mark > 1000 quote)
 4 circuit breaker           replay: trip => halt the session (never touches the global switch);
                             forward: quantlab.risk.run_circuit_breaker (engages the kill switch)
 5 Signal Router             Engine 05 gated_decision on the closed bar -> StrategySignal (stored once)
 6 Permission Checker        exact version + mode, unrevoked, valid at `now`, approval stage
 7 Data freshness            bar must be the latest closed bar, age <= policy max_data_age_seconds
 8 Regime constraints        entries only
 9 Session state             halted => entries blocked, exits allowed
10 Position Sizer            Decimal, lot/tick rounding, caps; exits = whole position, reduce-only,
                             protective stop excluded from working orders and cancelled first
11 Pre-Trade Risk Guard      quantlab.risk.assess_and_record (persisted RiskAssessment; merges
                             the persisted kill switch)            [one transaction with 12]
12 Order Manager             ExecutionRequest + Order(`new`) committed -> venue submit ->
                             answer committed
13 next bar                  fill, reconcile, record
```

Every step writes an `execution_events` row (`signal` - incl. holds -, `blocked_<step>`,
`risk_approved`, `risk_rejected`, `order_created`, `order_status`, `submit_timeout`, `submission_unknown`, `order_recovered`,
`reconciliation_mismatch`, `session_halted`, `circuit_breaker_trip`, `data_gap`, ...) - together
with `risk_assessments`, `audit_logs` and `contract_records` this is the audit trail.

## 4. Contracts

| Direction | Contract | Notes |
|---|---|---|
| in | `StrategySpecification` | via `strategy.registry.require_spec` (exact version) |
| in | `TradingPermission`, `StrategyApproval` | via `validation.lifecycle.list_permissions` / `get_approval` (revocation-aware) |
| in | `ValidationReport` | passing report's `out_of_sample_metrics` = expectation for health reports |
| in/out | `StrategySignal` | stored through `strategy.signals.store_signal` |
| out | `ExecutionRequest` | **schema change (backward compatible):** optional nullable `stop_loss_price` (no version bump; `pnpm contracts:gen` run) |
| out | `RiskAssessment` | written by `quantlab.risk.assess_and_record` |
| out | `OrderRecord` | published when an order reaches a terminal status |
| out | `PositionSnapshot` | every cycle (`reconciled`, `reconciliation_diff`) |
| out | `TradeOutcome` | one per closed round trip, `mode` = session mode (Engine 06 paper evidence) |
| out | `ExecutionQualityReport`, `StrategyHealthReport`, `ResearchFeedbackTask` | weekly cumulative health reports + final period |

**Paper evidence for Engine 06** (`validation.paper.collect_paper_evidence` /
`assess_paper_evidence`): Engine 07 publishes exactly what that interface reads -
`TradeOutcome` (mode `paper`, exact strategy version, `net_pnl_quote`) and
`StrategyHealthReport`s for consecutive weekly periods from the session start with cumulative
`observed_metrics.max_drawdown`, `deviations[].z_score`, `status` and `recommended_action`
(`test_health_reports_satisfy_engine06_paper_evidence`). Engine 06 counts only records dated at or
after the paper approval, so replays of data from before the approval never count as evidence.

## 5. Database (migrations 0700, 0701)

| Table | Purpose / constraints |
|---|---|
| `execution_sessions` | one paper/live account per strategy version + run parameters; `kind` replay/forward; cursor; `CHECK (kind='forward' OR mode='paper')` (live never replays) |
| `execution_requests` | append-only; `idempotency_key` UNIQUE; `risk_assessment_id` NOT NULL FK; trigger: the assessment is about this request, has the same decision and was evaluated against this request's permission |
| `orders` | `client_order_id` UNIQUE; `UNIQUE(request_id, purpose)`; composite `(request_id, mode)` / `(session_id, mode)` FKs (paper/live separation); insert trigger: request approved, same session, unrevoked permission of the same mode and exact version in Engine 06's `trading_permissions` (0701); update trigger: state machine `new -> submitted -> partially_filled -> filled / cancelled / rejected / expired`, terminal states final, identity columns immutable, filled qty monotonic; no delete |
| `fills`, `funding_payments`, `positions`, `execution_equity`, `trade_outcomes`, `execution_events`, `strategy_health_reports` | append-only (`forbid_mutation`) |
| `paper_venue_ledger` | the paper venue's own append-only state (accepted / rejected / terminated orders, fills, funding, bars) with unique keys per client order id / bar |

## 6. Failure handling and recovery

| Failure | Behaviour | Test |
|---|---|---|
| double submit / re-run | deterministic `client_order_id` (UNIQUE) + idempotent venue: the existing order is returned | `test_double_submission_is_idempotent` |
| submit timeout, accepted but response lost | ask the venue for the client order id, adopt it (1 submit) | `test_retry_after_timeout_is_safe[accepted_response_lost]` |
| submit timeout, not received | re-submit (safe, de-duplicated) up to 3 attempts | `test_retry_after_timeout_is_safe[not_received]` |
| outcome unknown after all attempts | order stays `new`, critical `submission_unknown`; next cycle `recover` resolves it | `test_unknown_submission_left_new_then_recovered` |
| crash between journal and venue, or after venue acceptance | restart the same command: cursor not advanced, `recover` adopts / re-sends, decision step sees the existing request; no duplicate orders, identical trades | `test_crash_mid_run_resumes_without_duplicates[before_venue/after_venue]` |
| reconciliation mismatch | `PositionSnapshot.reconciled=false`, critical event, session halted (audit), kill switch engaged via the risk API when large; no new orders | `test_reconciliation_mismatch_halts_and_engages_kill_switch` |
| kill switch engaged | the guard rejects exposure-increasing orders; exits (reduce-only, protective stop cancelled first) still go through; recovery after a human disengages | `test_kill_switch_blocks_entries_allows_exits_then_recovers` |
| permission revoked (Engine 06 pause) | `blocked_permission`, no new orders; the DB also refuses a hand-made order | `test_revoked_permission_blocks_new_orders` |
| data gap / stale bar | `data_gap` event / `blocked_data_freshness`, no order | `test_freshness_requires_the_latest_closed_bar` |
| venue connection lost | `ping` false => guard check `exchange_connection` fails | risk guard tests |

## 7. Security and observability

* Live trading requires `QUANTLAB_LIVE_TRADING_ENABLED=true` **and** a live permission **and** a
  human approval to `controlled_live_eligible` **and** keys; `BinanceUsdmExchange` refuses to be
  constructed otherwise and the risk guard re-checks flag, permission and approval per request.
* API keys come only from the environment through `Settings.secret` (`BINANCE_API_KEY`,
  `BINANCE_API_SECRET`), are held in a redacting wrapper, sent only as the `X-MBX-APIKEY` header /
  HMAC signature, never logged, never stored, never in exceptions or `repr`.
* **Least privilege (operator checklist):** a dedicated sub-account API key with *Enable Futures*
  only; **withdrawals disabled**; universal transfer / margin / options disabled; IP allow-list;
  keys rotated and stored in the deployment's secret store, never in the repository or `.env`
  files that are committed.
* Live order placement is a skeleton: protective brackets are refused (fail closed), per-fill
  detail and funding reconciliation are not wired. It has never sent a request.
* Observability: `execution_events` (severity info/warning/critical) mirrored to structured JSON
  logs (`log_event`, secret redaction), `quantlab execution sessions|orders|positions|
  health-report|kill-switch-status`.

## 8. Test plan

`python/tests/execution/` (integration tests use a dedicated temporary database, never the dev
DB; all data SYNTHETIC; permissions obtained only through Engine 06's lifecycle API under a
TEST-ONLY lenient gate policy and TEST-ONLY risk policy):

* `test_paper_consistency.py` - paper replay vs Engine 05 event-driven backtest.
* `test_workflow.py` - permission / risk gating, revocation, kill switch, reconciliation,
  idempotency, retries, crash recovery, attribution, health reports + Engine 06 evidence.
* `test_live_and_secrets.py` - live unreachable by default, signing vector, no key leakage,
  paper/live separation (code + DB).
* `test_units.py` - sizing, permission checks, client order ids, state machine, reconciliation,
  point-in-time routing (no look-ahead), freshness.
* `test_cli.py` - CLI end to end incl. `paper-step` catch-up.

**Consistency tolerance:** exact equality of entry/exit time, direction, quantity and prices for
every trade closed by signal, stop or max-holding; fees/slippage/funding/net PnL equal to 1e-12
(they are floats in `TradeOutcome`). The only difference: the backtest liquidates at the end of
the window (`end_of_data`) while the paper session keeps the position open (asserted).

## 9. Usage

```bash
quantlab execution paper-run --strategy BTC-001 --version 1.0.0 \
    --start 2026-09-12T01:00:00Z --end 2026-12-11T00:00:00Z [--capital 100000 --latency-ms 500 --label x]
quantlab execution paper-step --strategy BTC-001 --version 1.0.0      # cron: hourly, after the close
quantlab execution sessions
quantlab execution orders --session <id> [--open]
quantlab execution positions --session <id>
quantlab execution health-report --session <id> [--start .. --end ..]
quantlab execution kill-switch-status
```

Without a paper `TradingPermission` every decision is `blocked_permission` and no order exists.
`paper-run` is resumable: re-running the same command continues after the last processed bar.

## 10. Real-data run (BTC-001 @ 1.0.0)

Engine 06 rejected / returned every strategy (BTC-001..004, BENCH-001) at methodology review, so
**no real paper permission exists** and none was created in the dev DB.

1. **Refusal on the dev DB (read only):** `find_permission(BTC-001@1.0.0, paper)` -> none;
   `check_grant` -> `no paper TradingPermission for BTC-001@1.0.0`; Engine 06 lifecycle stage
   `rejected`. No order can be created.
2. **Temporary database** (created, migrated, dropped afterwards): the real dataset metadata rows
   were copied from the dev DB and the real Parquet files read in place with SHA-256 verification
   (`candles.binance.usdm_perp.BTCUSDT.1h` v1 `14ecbb28...`, `.4h` v1 `0159c1ff...`,
   `funding_rates...` v1 `3170b3ad...`; 34,560 1h bars, funding until 2026-11-30 16:00).
   * Replay **without permission**, 2026-09-18 -> 09-19 (contains BTC-001's first entry signal of the
     period): 24 cycles, 17 hold, **7 `blocked_permission`**, 0 requests, 0 orders.
   * A **TEST-ONLY** paper permission was then obtained through Engine 06's lifecycle API
     (`run_validation` + `apply_report` for all five report stages) under a TEST-ONLY lenient gate
     policy (`test_only_lenient_engine07_real_run`, threshold 0 - NOT a real validation) and a
     TEST-ONLY risk policy created by `human:TEST-ONLY-operator-engine07-real-run` (max notional
     300k, leverage 3, stop loss required, drawdown reduce-only 15 % / halt 25 %). Approval
     2026-09-12 00:04, valid 90 days. Validation windows: IS 2025-03-01..2026-03-01,
     OOS 2026-03-01..2026-09-11 (the paper window does not overlap them).
   * **Paper replay 2026-09-12 01:00 -> 2026-12-11 00:00** (2,159 real 1h bars, capital 100,000
     USDT, latency 500 ms; 106 s): 19 orders approved by the guard (13 entries, 6 strategy exits)
     + 7 venue-side stop fills, 0 rejections, fill rate 1.0, final position flat and reconciled,
     session `completed`, no halt, no kill switch.
   * Result: 13 round trips, **net +4,020.19 USDT (+4.02 %)**, gross +5,083.85, fees 660.23,
     slippage 462.85, funding -59.42 (received; funding after 2026-11-30 16:00 is not charged -
     no data), max drawdown 7.93 %, Sharpe 1.26, win rate 30.8 % (4 wins, 9 losses, 7 stop-outs).
     Attribution identity gross = net + fees + slippage + funding holds.
   * **Consistency:** the Engine 05 event-driven backtest over the same window gives 13 trades and
     identical entry/exit times, quantities, prices and net PnL (4,020.19) - zero difference.
   * Health report: `healthy`, expectation = the TEST-ONLY validation report's OOS metrics (OOS
     Sharpe -0.28, win rate 13 %, 30 trades in 4,656 bars, max DD 11.0 %); deviations within
     |z| <= 1.85 (win rate), no feedback tasks. Execution quality: slippage 3.73 bps vs 3.72 bps
     modelled (equal by construction in paper), implementation shortfall vs the decision close
     3.75 +/- 1.00 bps, fees 5.0 bps, latency 500 ms.
   * Engine 06 `assess_paper_evidence`: **not passed** - only 13 round trips (< 20); duration 90 days,
     status, drawdown, |z| and expectancy gates pass.

Honest reading: 13 trades over 3 months is far too little evidence; the positive result depends
on one max-holding short (+6,470.80) and the strategy was rejected by the real validation. This
run demonstrates that the workflow is correct on real data, not that BTC-001 is profitable.

## 11. Known limitations

* Paper venue: market orders + venue-attached protective stop / take-profit only; one instrument
  per session; one position per session (no portfolio across strategies).
* Funding after the last stored funding event is not charged (same as the backtest; reported as
  `funding_until`).
* The risk guard requires a valid permission for exits too: after a revocation an open position
  is closed only by its venue-side protective stop (or a human). Engine 06/07 should decide
  whether revocation should allow reduce-only exits.
* Permission expiry is judged against the cycle clock (simulated in replays); Engine 06 paper
  permissions are valid 90 days, so a replay window must lie within that validity.
* Several sessions of the same strategy version (e.g. different labels or capital) publish
  separate `TradeOutcome`s; Engine 06 should de-duplicate evidence by session
  (`provenance` names the `execution_session`).
* Live adapter: skeleton only (no brackets, no user-data stream, no fill-level detail), never
  exercised against the exchange.
* Health status for past periods uses the kill-switch / session state at report time.

## 12. Acceptance criteria (§12)

| Criterion | Evidence |
|---|---|
| Idempotent order submission | `test_double_submission_is_idempotent`, `test_crash_mid_run_resumes_without_duplicates`, UNIQUE `client_order_id` |
| Safe retry / timeout handling | `test_retry_after_timeout_is_safe[*]`, `test_unknown_submission_left_new_then_recovered` |
| Exchange state reconciliation | `test_reconciliation_mismatch_halts_and_engages_kill_switch`, `test_reconcile_detects_position_cash_and_order_mismatches` |
| No order without permission and risk approval | `test_no_order_without_permission`, `test_failed_risk_assessment_means_no_order`, `test_revoked_permission_blocks_new_orders` (incl. DB trigger refusals) |
| Complete audit trail | `execution_events` + `risk_assessments` + `audit_logs` + contracts; asserted in the tests above (events, assessments, halt audit) |
| Emergency stop and recovery | `test_kill_switch_blocks_entries_allows_exits_then_recovers` |
| Paper/live separation | `test_paper_permission_cannot_place_live_orders`, `test_paper_venue_cannot_serve_a_live_session`, `test_live_is_unreachable_by_default` |
| Secrets stored securely, never logged | `test_live_adapter_never_leaks_keys`, `test_settings_and_json_logs_redact_secrets`, `test_paper_run_never_logs_or_stores_secrets` |
| API keys least-privilege, withdrawals disabled | operator checklist (section 7); keys never needed for paper; live construction refused without all gates |
| Paper replay consistent with backtest | `test_paper_replay_matches_event_driven_backtest` |
| Engine 06 paper-evidence interface | `test_health_reports_satisfy_engine06_paper_evidence` |

## Addendum (integration) - wind-down after revocation

Exits of an existing position are no longer blocked by a revoked/expired permission:
`check_grant(..., wind_down=True)` for exits, the risk guard independently verifies the order is
exposure-reducing, and migration `0702_execution_wind_down.sql` lets the orders trigger accept
reduce-only orders of reduce-only, risk-approved requests after revocation. Entries still need an
unrevoked permission. Test: `test_workflow.py::test_revocation_with_open_position_still_allows_wind_down`
(the open trade closes exactly as in the unrevoked reference session; no new round trips).

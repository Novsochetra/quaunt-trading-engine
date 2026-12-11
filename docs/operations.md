# Operations: daily pipeline, weekly and monthly workflows, dev dataset

Master plan §17 (operating workflows) and §20 (definition of done). Every step below is an
existing CLI command (`cd python && uv run quantlab ...`); the scripts only sequence them.

## 1. Scripts

| Script | Purpose |
|---|---|
| `scripts/daily_pipeline.sh` | §17 daily workflow on the dev DB (below). Idempotent, fail-fast, per-step log. |
| `scripts/live_dashboard.sh` | Live mode: starts the database (Homebrew) and the dashboard, then runs the daily pipeline now and 5 minutes after each hour. Ctrl+C stops it. |
| `scripts/paper_step_all.sh` | Hourly Engine 07 `paper-step` for every version holding an active paper permission. |
| `scripts/pipeline_helpers.py` | Read-only helpers used by the scripts: incremental regime start, active paper permissions, data-health summary. |
| `scripts/rebuild_dev_db.sh` | **Destructive** clean rebuild of the dev DB from real data (`CONFIRM_REBUILD=yes`). |
| `scripts/check.sh` | Full quality gate (contracts drift, biome, tsc, vitest, ruff, mypy, pytest). |

Environment: `QUANTLAB_DATABASE_URL` (default
`postgresql://quantlab:quantlab@localhost:5432/quantlab`), `QUANTLAB_DATA_DIR` (default
`<repo>/data`), `ANTHROPIC_API_KEY` (optional; enables the real Claude briefing),
`QUANTLAB_LIVE_TRADING_ENABLED` (leave unset: live trading stays off).

## 2. Daily pipeline (`scripts/daily_pipeline.sh`)

| # | Step (log name) | Command(s) | §17 daily item |
|---|---|---|---|
| 1 | `migrate` | `quantlab db migrate` | - |
| 2 | `market.ingest_candles.<market>.<tf>`, `market.backfill.*` | `market ingest-candles --market spot\|usdm_perp --interval 1h\|4h --start <today-7d>` (perp: `--no-rest`, fapi is geo-blocked) + `market backfill` | 1 validate market data ingestion |
| 2 | `market.ingest_derivatives` | `market ingest-derivatives --start <first day of previous month> --kinds funding,open_interest,mark_price,index_price,premium_index` (funding is published monthly) | 1 |
| 2 | `market.quality_report.*`, `market.register_features` | `market quality-report --kind candles --start <today-7d>` (every ingestion job also writes one) | 1 |
| 3 | `news.calendar_sync`, `news.collect`, `news.verify` | `news calendar-sync`, `news collect`, `news verify` | 2 news + economic event feeds |
| 4 | `market.snapshot.*`, `market.derivatives_snapshot` | `market snapshot --market spot --with-book`, `market snapshot --market usdm_perp`, `market derivatives-snapshot` | 3 market snapshots |
| 5 | `regime.classify.rules`, `regime.latest` | `regime classify --model rules --start <newest stored - 1 day>` (labels always use the full stored history; an already stored window inserts nothing), `regime latest --stored` | 4 classify regimes |
| 6 | `ai.brief` | `ai brief --date <today> --provider anthropic` **only if `ANTHROPIC_API_KEY` is set**; otherwise the step logs `SKIPPED` - a briefing is never faked. The output is a DRAFT for `quantlab ai review`. | 5 sourced market briefing |
| 7 | `execution.paper_step` | `execution paper-step` per version with an active paper permission (none today: logs "nothing to paper trade"), `execution kill-switch-status` | 8 paper positions + system health |
| 8 | `summary` | `pipeline_helpers.py health`: latest dataset versions, latest quality report per dataset, news source status, stored regimes, AI drafts awaiting review, kill switch | 6 unusual observations, 8 system health |

Daily item 7 ("check active research experiments") is a human review: `quantlab research search
--status tested` / `--status failed`.

Behaviour:

* `set -euo pipefail`; an `ERR` trap logs `[<step>] FAILED (exit N)` and exits with that code.
  Re-running after a failure is safe (all steps are idempotent).
* Per-step log lines `UTC-time [step] start|ok (Ns)`; full output is tee'd to
  `$QUANTLAB_DATA_DIR/logs/daily_pipeline_<UTC run id>.log`.
* A `flock` on `$QUANTLAB_DATA_DIR/logs/daily_pipeline.lock` prevents overlapping cron runs
  (exit 75 when another run holds it).
* `daily_pipeline.sh` and `paper_step_all.sh` run on Linux and on stock macOS (bash 3.2, BSD
  `date`, no `flock` command); date arithmetic and the lock live in `pipeline_helpers.py`.
* `PIPELINE_SKIP_NETWORK=1` skips the network steps (market + news ingestion, REST book) and runs
  everything else on stored data; `PIPELINE_LOOKBACK_DAYS` (default 7) sets the candle window.

### Live mode (`scripts/live_dashboard.sh`)

* Runs only while its terminal is open. It starts nothing at login.
* A failed update is retried after 5 minutes; the dashboard shows "update failed".
* `ANTHROPIC_API_KEY` is removed for these runs, so no AI briefing is generated (or paid) each hour.
* State for the dashboard: `$QUANTLAB_DATA_DIR/live_updates.json`.
* Datasets are immutable, so each update with a new 1h candle adds about 10 MB (measured 2026-12-11),
  roughly 250 MB per day when it runs all day.

### Cron

```cron
# m  h  dom mon dow  command                                   (times in UTC)
17   3  *   *   *    cd /home/user/quant-lab && scripts/daily_pipeline.sh >/dev/null 2>&1
7    *  *   *   *    cd /home/user/quant-lab && scripts/paper_step_all.sh >> data/logs/paper_step.log 2>&1
```

03:17 UTC: Binance publishes the previous day's archives during the early UTC hours (the USD-M
perp candles, mark/index/premium klines and open interest only exist in the archives here).
The hourly paper step runs a few minutes after each 1h close. Put `ANTHROPIC_API_KEY` in the cron
environment only if real briefings are wanted.

## 3. Weekly research workflow (§17)

| §17 item | Commands |
|---|---|
| 1 Review important events and market reactions | `news list-events --as-of <now> --category monetary_policy` (and other categories); `news event-study-request --event-id nev_... --symbol BTCUSDT --market-type spot --timeframe 1h --pre 24 --post 72`; `research event-study --requests esr_... --hypothesis hyp_...` |
| 2 Review accepted / rejected / inconclusive hypotheses | `research search --status accepted\|rejected\|inconclusive`; `research report --finding fnd_...`; rule findings stay `draft` until a human decides (`research finding-decide --human ...`) |
| 3 Investigate regime changes | `regime stats --model rules --start <7 days ago>`; `regime compare-models --start <...>` (rules stays default unless the comparison justifies a change) |
| 4 Review strategy experiments | `strategy list`; `strategy report --runs bt_...`; parameter searches are recorded (`strategy param-search` never adopts) |
| 5 Review validation results | `validation list --strategy S --version V`; `validation report --id vr_... --metrics`; `validation status` |
| 6 Examine execution quality | `execution sessions`; `execution health-report --session xs_...` (slippage vs model, fill rate, deviations) |
| 7 Prioritize next week's questions | `research question-add ...`; `ai list --status draft` + `ai review` for AI-drafted hypotheses (a human review is required before any experiment) |

## 4. Monthly review (§17)

| §17 item | Commands |
|---|---|
| 1 Audit data quality | `market datasets`; `market quality-report --market spot\|usdm_perp --interval 1h\|4h --kind candles\|funding_rates\|open_interest --start <month start>`; `market backfill`; open-interest and funding are re-ingested by the daily pipeline as their monthly archives appear |
| 2 Review research reproducibility | `research study-run --name vol_compression --rerun --no-decide` and `--name oi_trend ...`: the `results_hash` must equal the stored one (see section 5) |
| 3 Strategy performance by regime | `strategy report --runs bt_...` (per-regime tables); `regime stats --model rules` |
| 4 Check for strategy degradation | `execution health-report --session xs_...`; `validation paper-evidence --strategy S --version V` |
| 5 Review risk and operational incidents | `execution kill-switch-status`; `risk policy-show --policy-id ...`; `execution sessions` (halted sessions, `halt_reason`); pipeline logs in `data/logs/`; `audit_logs` (append-only) |
| 6 Retire or pause strategies when criteria require it | `validation pause\|retire\|reject --strategy S --version V --actor human:<id> --reason ...` (revokes permissions; an AI may only pause) |
| 7 Update research priorities | `research question-add`; review this document's "Current dev dataset" section |

## 5. Current dev dataset

Rebuilt from scratch on **2026-12-11** with `CONFIRM_REBUILD=yes scripts/rebuild_dev_db.sh`
(12:06:57 -> 12:18:18 UTC, exit 0), followed by one `scripts/daily_pipeline.sh` run
(12:20:23 -> 12:21:28 UTC, exit 0). `quantlab` was dropped and recreated, the stale
`quantlab_live_demo` database was dropped, and all 14 migrations (0001 ... 0800) were applied.
Every number below comes from that run; nothing was hand-entered.

**Market (Engine 01), real Binance public data, 2023-01-01 -> 2026-12-11**

| dataset | rows | latest quality |
|---|---|---|
| candles spot BTCUSDT 1h / 4h | 34,570 / 8,643 | pass / pass |
| candles usdm_perp BTCUSDT 1h / 4h | 34,560 / 8,640 | pass / warn |
| mark / index / premium-index klines 1h | 34,560 each | pass |
| funding rates (to 2026-11-30) | 4,290 | pass |
| open interest 5m | 414,587 | warn (133 missing intervals over the full history) |

30 dataset versions, 56 feature definitions, 2 market snapshots + 1 order book + 1 derivatives
snapshot. The full-history spot 1h report is `warn` (2 missing bars, 2023-03-24, the Binance
spot trading halt - a real gap, not repaired). Perp candles come from the daily archives
(`--no-rest`), so they end at the last completed UTC day.

**News and calendar (Engine 02)**: 20 enabled sources, all `ok`; 520 articles, 508 events
(verification: 388 `verified_primary`, 6 `corroborated`, 114 `unverified`); 81 economic
calendar events (77 series). One `EventStudyRequest` for the FOMC rate decision of 2026-12-09
(pre 24 h, post 72 h).

**Research (Engine 03)**: 3 experiments, rule-decided findings (all `review_status=draft`, no
human review yet): vol-compression relative-vol hypothesis `accepted`
(`fnd_2d0cdd51...`), absolute-vol variant `rejected` (`fnd_ab0673ee...`), OI-trend
hypothesis `inconclusive` (`fnd_ff55ceeb...`). The vol-compression study reproduced the
pre-rebuild `results_hash` (`f369b4ec...`).

**Regime (Engine 04)**: `regime_rules` (default) and `regime_hmm` (alternative), 34,560
observations each (2,233 warm-up), 525 and 508 transitions; 69,120 `MarketRegime` contracts.
Latest label (both models): `sideways_high_vol` at 2026-12-11T00:00Z.

**Strategies (Engine 05)**: BTC-001..004 and BENCH-001 registered by `system:bootstrap`.
In-sample exploration backtests only (2023-03-01 -> 2025-07-01):

| strategy | net return | Sharpe | max DD | trades |
|---|---|---|---|---|
| BTC-001 | +0.9% | 0.09 | 16.1% | 132 |
| BTC-002 | -91.6% | -2.78 | 92.5% | 1,073 |
| BTC-003 | -67.9% | -1.08 | 75.1% | 590 |
| BTC-004 | -59.1% | -0.60 | 67.2% | 541 |
| BENCH-001 (buy and hold) | +309.4% | 1.41 | 38.7% | 1 |

No full-period backtests were run, so the OOS window (2025-07-01 -> 2026-11-30) is untouched
by exploration.

**Validation (Engine 06)**, actor `system:engine06.validation`, gate policy `default` v1:
BTC-001..004 passed `exploratory_backtest` and then **failed `methodology_review` -> `rejected`**
(BTC-001: profit factor 1.01 < 1.1, deflated Sharpe 0.56 < 0.95; BTC-002..004 also negative
Sharpe). BENCH-001: `needs_more_research` (1 trade < 30) -> `returned_for_research`.
9 `ValidationReport`s, 9 `StrategyApproval`s (all system), **0 trading permissions**, no
human approvals (none were fabricated).

**Execution (Engine 07)**: no paper permission exists, so `paper_step_all.sh` does nothing.
Refusal demo replays (2026-11-01 -> 2026-11-03): BTC-001 held for all 48 bars (no entry
signal, so nothing to refuse); BTC-002 produced 11 entries, all `blocked_permission`
("no paper TradingPermission for BTC-002@1.0.0"); **0 orders**. The rebuild script now uses
BTC-002 for the demo. Kill switch not engaged.

**AI layer**: no `ANTHROPIC_API_KEY` in this environment, so no brief was generated (logged as
SKIPPED); 0 AI drafts awaiting review.

Run ids quoted in the engine docs (`docs/engines/*.md`) refer to the pre-rebuild database and
no longer resolve in this database; the vol-compression study hash above shows the research results reproduce.

## 6. End-to-end test

`python/tests/integration/test_end_to_end.py` (`@pytest.mark.integration`, own temporary
database `quantlab_e2e_<hex>`, temporary data dir, no network, ~1 min) runs one deterministic
flow through the public APIs of all engines and the AI layer:

1. Engine 01 ingests the recorded REAL Binance spot archive day 2026-12-09 (1h + native 4h,
   4h verified against the 1h resample) with the recorded spot REST server, registers the metric
   features, publishes quality reports and a `MarketSnapshot`. SYNTHETIC perp 1h/4h candles and
   funding (3,600 bars from 2024-01-01, clearly labelled) are written through Engine 01's
   normalized-dataset path (`append_series`, `publish_reference`, `assess_candles`,
   `persist_report`) and read back through `quantlab.market.loader`.
2. Engine 02 syncs the recorded calendars, collects the recorded feeds, checks the point-in-time
   event list and creates an `EventStudyRequest` for the 2026-12-09 FOMC decision (aligned on the
   official 19:00Z release time).
3. Engine 03 runs that event study on the real spot bars, critiques it deterministically and
   lets the pre-registered rule decide (one event: `inconclusive`); an AI decider is refused.
4. Engine 04 classifies and persists the rules regimes (idempotent re-run).
5. Engine 05 registers the BTC-001 rules under id `ETOE-001` with actor `system:e2e-bootstrap`,
   runs an in-sample exploration backtest and proposes a candidate.
6. Engine 06 validates all five report stages under the TEST-ONLY gate policy
   `test_only_lenient_e2e_integration` (named as such in every report), approves through the
   lifecycle (system actor) and issues the paper permission against a TEST-ONLY risk policy
   created by a synthetic human.
7. Engine 07 paper-replays 700 bars; `TradeOutcome`s, health reports and Engine 06's
   paper-evidence assessment (honestly not passed: < 30 days).
8. The AI layer drafts the daily brief with the deterministic `FakeProvider` (stored as a draft).

Invariants asserted: AI cannot approve (schema, lifecycle, DB CHECK), AI cannot review AI output
or disengage the kill switch, `controlled_live_eligible` requires a human, no stage skipping,
`human_approval` needs passing paper evidence, live execution refused with default settings (and
with a paper permission even if the flag were on), kill switch engaged => no orders and every
rejected decision cites `kill_switch`, every `contract_records` payload validates against its
canonical schema, `contract_records`/`audit_logs` refuse UPDATE/DELETE, perturbing every bar after
`t` changes neither the Engine 04 labels nor the Engine 05 signals up to `t`, stored regime labels
equal the labels Engine 05 computes in process.

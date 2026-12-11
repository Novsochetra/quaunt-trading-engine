# Engine 06 - Validation & Risk: independent validation and approval manager (`quantlab.validation`)

Scope of this document: the **validation half** of Engine 06 (master plan §11). The deterministic
risk core (`quantlab.risk`, pre-trade guard, kill switch) is documented in
[engine06_risk.md](engine06_risk.md). This package produces the `ValidationReport`,
`StrategyApproval` and `TradingPermission` records that the risk core's `check_permission`
consumes.

## 1. Responsibility and boundaries

* **Independent validation** of an exact strategy version, through Engine 05's strategy and
  backtest code on pinned, hash-verified datasets. It never trusts Engine 05's own metrics.
  * leakage checks
  * methodology review, including the Deflated Sharpe Ratio
  * out-of-sample evaluation, walk-forward and purge/embargo
  * cost stress and parameter sensitivity
  * regime and period concentration
  * drawdown and tail risk
* A **versioned, content-hashed gate policy** turns metrics into `pass` / `fail` /
  `needs_more_research` for a target stage.
* **Approval manager**: the promotion lifecycle `research_candidate -> exploratory_backtest ->
  methodology_review -> out_of_sample_validation -> walk_forward_validation -> paper_trading ->
  human_approval -> controlled_live_eligible`, plus `paused`, `rejected` and `retired`. It
  issues and revokes `TradingPermission`s.
* Boundaries:
  * Imports only `common`, `contracts`, `market`, `regime`, `research`, `strategy`, `sim` and
    `risk`. It never imports `ai`; `tests/architecture/test_boundaries.py` checks this.
  * It does not place orders; that is Engine 07.
  * It does not change risk limits; those are the risk core's human-only policies.
  * It does not modify strategies: a failed version stays failed, and a fix is a new version
    in Engine 05.
* **AI never approves.** This is enforced at three levels:
  * contract: the `strategy_approval` schema
  * code: `lifecycle._no_ai`
  * DB: CHECK constraints plus a trigger

  An AI actor may only *pause*, which is the safer direction.

## 2. Module design

| Module | Content |
|---|---|
| `measures.py` | Daily equity/returns, Sharpe, PSR, expected max Sharpe, `deflated_sharpe`, seeded block-bootstrap Sharpe CI, drawdown path/duration, expected shortfall, worst windows, bootstrap max drawdown, `tail_risk`. Pure. |
| `policy.py` | `PROMOTION_ORDER`, `REPORT_STAGES`, `GateSpec`, `GateResult`, `PaperPolicy`, `GatePolicy` (version + content hash), `DEFAULT_POLICY`, `evaluate_gates`, `decide`. |
| `dataops.py` | `truncate_data` (as-of cut), `perturb_future` (seeded perturbation after a cut), `recompute_regime` (Engine 04 `classify_regime`), `scale_costs`, `scale_funding`. |
| `leakage.py` | Future-perturbation test (features and decisions), warm-up check, next-bar execution check, split checks (disjoint, pre-declared, OOS not used for selection or by another version, exploration warning), dataset hash check, code-commit check. |
| `methodology.py` | Cost-model violations, engine check, multiple-testing (DSR) metrics. |
| `robustness.py` | Cost stress (fees + slippage + funding x m, plus funding-only), parameter sensitivity (neighbours), regime P&L concentration, return excluding the best month. |
| `walkforward.py` | `WalkForwardConfig` (rolling or anchored, embargo), `make_folds`, `walk_forward` (the selector sees data truncated at the train end), `grid_selector`. |
| `runner.py` | `ValidationInputs` -> `validate()` -> `ValidationOutcome` (report contract, metrics, details). Pure apart from Engine 05 backtests. `make_request`. |
| `store.py` | `run_validation` (declares the split, loads pinned data, gathers prior use and trial disclosure, persists), `get_report`, `list_runs`, `report_metrics`, `trial_info`, `split_context`. |
| `paper.py` | Engine 07 paper-evidence interface: `PaperTradingEvidence`, `collect_paper_evidence`, `assess_paper_evidence`, `record_assessment`. |
| `lifecycle.py` | `approve`, `apply_report`, `reject`, `return_for_research`, `pause`, `resume`, `retire`, `current_stage`, `history`, `issue_permission`, `get_permission`, `list_permissions`, `revoke_permissions`. |
| `cli.py` | `quantlab validation ...` |

## 3. Data flow

1. `ValidationRequest`: strategy version, pinned datasets, target stage, IS/OOS windows, WF
   config, stress multipliers, seed, candidate. `run_validation` publishes it.
2. First request per version: the IS/OOS split is stored in `validation_splits`. A later
   request with a different split is a **blocking** finding (`split_predeclared`).
3. Data are loaded through Engine 05 `load_strategy_data` with the requested pins.
   * Each ref is re-hashed: SHA-256 of the stored file must equal the ref and the registry.
   * The end is IS end for `exploratory_backtest` / `methodology_review`, and OOS end from
     `out_of_sample_validation` on. **Pre-OOS stages physically cannot see OOS data.**
4. In-sample: event-driven backtest on data truncated at IS end.
   * Then leakage checks, methodology review and DSR.
   * The number of trials is the larger of the Engine 05 candidate's `parameter_trials` and the
     Engine 05 log's distinct `params_hash`. If there is neither, trials are undisclosed and
     the stage fails.
5. OOS stages add:
   * the OOS run
   * cost stress (1x, 1.5x, 2x, 3x, and funding-only)
   * parameter sensitivity (each numeric parameter x 0.5, 0.75, 1.25, 1.5, evaluated **on IS
     only**)
   * regime and month concentration
   * tail risk
   * a seeded bootstrap Sharpe CI
6. Walk-forward over IS start..OOS end: rolling or anchored folds, an embargo between train and
   test, and an optional train-only parameter selector.
7. The gates of `GatePolicy.for_stage(target)` are applied; they are cumulative. The
   `ValidationReport` is published, and rows go to `validation_runs` and `validation_metrics`
   plus `audit_logs`.
8. `apply_report` / `approve`:
   * A `StrategyApproval` is built through the schema, inserted (the DB trigger checks it) and
     published.
   * On approval to `paper_trading`, a paper `TradingPermission` is issued against a
     human-created risk policy.
   * Live permissions are issued only after a human approves `controlled_live_eligible`.

### Deflated Sharpe Ratio (`measures.deflated_sharpe`)

Computed on **daily** net returns (calendar UTC days, last equity of each day; 365 periods per
year). Bailey and López de Prado (2014):

```
PSR(SR*) = Φ( (SR - SR*) * sqrt(n - 1) / sqrt(1 - γ3*SR + (γ4 - 1)/4 * SR²) )
SR0      = sqrt(V) * ( (1 - γ) * Φ⁻¹(1 - 1/N) + γ * Φ⁻¹(1 - 1/(N*e)) ),   γ = 0.5772156649
DSR      = PSR(SR0)
```

Where:
* SR is the per-period Sharpe; n is the number of daily observations.
* γ3 is skewness and γ4 is (non-excess) kurtosis of daily returns.
* N is the number of disclosed trials (SR0 = 0 for N = 1).
* V is the variance of the trial Sharpes when at least 2 are available (Engine 05
  `parameter_trials` metrics, annualised / sqrt(365)). Otherwise it is the null approximation
  1/(n-1).

Gate: `is.deflated_sharpe >= 0.95`.

### Leakage checker

* **Future perturbation** (blocking). At `leakage_cuts` cut bars in the evaluated window:
  * Every observation available after the cut is perturbed: OHLC random-walk factor, volume
    x U(0.3, 3), 4h context bars closing after the cut, funding x (-3), and regime labels
    (rotated, or recomputed by Engine 04 on the perturbed candles).
  * The strategy is re-run. Its features and decisions at bars <= cut must be identical
    (rtol 1e-9).
  * This catches `shift(-1)`, centred windows, full-sample normalisation, and context or
    regime joins that use unfinished bars.
* **Next-bar execution** (blocking): no fill precedes the close of its signal bar.
* **Warm-up** (blocking): all signal features are ready (lookbacks satisfied) before the
  evaluated window starts.
* **Split** (blocking):
  * IS < OOS
  * the split equals the declared split
  * no Engine 05 parameter search or `param_search` run touches the OOS
  * the OOS was not already evaluated for another version of the strategy
  * Exploratory or report runs over the OOS are a **warning**, recorded in the report.
* **Datasets** (blocking, integrity): every ref is re-hashed and pinned.
* **Code commit** (warning): the spec's code commit differs from the validator's commit.

### Gate policy `default` v1 (content-hashed; the hash is stored in each report)

Kinds:
* `integrity`: failing it gives `fail`.
* `quality`: failing it gives `fail`. If it cannot be measured, the result is
  `needs_more_research`.
* `evidence`: failing it gives `needs_more_research`.

| Stage (cumulative) | Gates | Rationale (short) |
|---|---|---|
| exploratory_backtest | `datasets_verified`, `costs_modelled` (fees, slippage, funding for perps), `is_min_trades >= 30` | No result counts without verified data, realistic costs and a minimal sample. |
| methodology_review | `no_blocking_leakage`, `next_bar_execution`, `parameter_trials_disclosed`, `is.sharpe > 0`, `is.profit_factor >= 1.1`, `is.deflated_sharpe >= 0.95` | Net edge must survive costs and the multiple-testing deflation. |
| out_of_sample_validation | `oos.trade_count >= 20`, `oos.sharpe > 0`, `oos.sharpe_ci_low > 0` (90% block bootstrap), `oos.net_return > 0`, `oos.profit_factor >= 1.1`, `oos.max_drawdown <= 25%`, `oos/is Sharpe >= 0.3`, `stress.x2` net return and Sharpe > 0, sensitivity share positive >= 0.6 and median ratio >= 0.5, regime P&L share <= 0.8, return ex-best-month > 0, `oos.cvar95_daily >= -4%`, bootstrap MDD p95 <= 35% | Edge must persist out of sample, survive 2x costs, not hinge on one parameter point, regime or month, and have tolerable tails. |
| walk_forward_validation | `wf.folds >= 4`, `wf.trade_count >= 30`, positive-fold share >= 0.6, aggregate Sharpe > 0, worst fold MDD <= 25% | Stability through time. |
| paper_trading | `freshness.days_since_oos_end <= 60` | Do not start paper trading on stale validation. |

`PaperPolicy` (for `paper_trading -> human_approval`):
* at least 30 days and at least 20 closed paper trades
* latest health status `healthy` or `watch`
* no `halted` status and no pause/retire recommendation
* paper max drawdown <= 15%
* latest |z| of deviations <= 3
* expectancy t-stat >= -2

The thresholds are pre-registered constants, not fitted to the lab's strategies. Any change is a
new policy version. Approvals check that the report's policy hash equals the approval policy's
hash.

## 4. Contracts in / out

| Contract | Direction | Notes |
|---|---|---|
| `validation_request` | in (published) | Backward-compatible additions: `walk_forward.anchored` (default false), `random_seed`, `candidate_id`. |
| `validation_report` | out | Backward-compatible addition: optional `gate_policy` {policy_id, version, content_hash}. |
| `strategy_approval` | out | Unchanged; its AI and human rules are enforced via `from_payload`. |
| `trading_permission` | out | Unchanged. Revocation is append-only (contract records are immutable): read effective state with `lifecycle.get_permission`, not from the contract store. |
| `strategy_candidate`, `strategy_spec` | in | Read from Engine 05. |
| `trade_outcome`, `strategy_health_report` | in | Paper evidence from Engine 07 (section 9). |

`pnpm contracts:gen` was run (Python models and `ts/contracts/src/generated.ts`).

## 5. DB tables (`db/migrations/0620_validation.sql`)

All tables are append-only, guarded by the `forbid_mutation` trigger.

| Table | Purpose |
|---|---|
| `validation_splits` | Pre-declared IS/OOS split per strategy version. |
| `validation_runs` | Completed or failed runs: decision, windows, `oos_evaluated`, gate policy id/version/hash/json, request, report, report hash, details, seed, code commit, error, actor. CHECK: completed if and only if decision and report are set. |
| `validation_metrics` | (report_id, name, value) for every metric. |
| `paper_trading_assessments` | Each paper-evidence assessment (gates, evidence ids, policy). |
| `strategy_approvals` | Ordered `seq` per version. CHECKs: AI only `paused`, never `approved`; `controlled_live_eligible` and approval to `human_approval` only by a human. The `strategy_approval_transition` trigger (advisory lock) enforces the rules below. |
| `trading_permissions` | FK to the approval and to `risk_policies(policy_id, version)`. Trigger: live needs a human approval to `controlled_live_eligible`; paper needs an approval to `paper_trading` or later. |
| `trading_permission_revocations` | Append-only revocations (pause, retire, reject, or manual). |

The `strategy_approval_transition` trigger enforces:
* `seq` = previous + 1, and `stage_from` = the current stage
* no transitions after `rejected` / `retired`
* `approved` means the next stage only, or a human resume to the paused-from stage
* report stages need a completed **passing** run for the same version and stage
* `human_approval` / `controlled_live_eligible` need a passing paper assessment

## 6. Failure and recovery

* Any exception during a run stores a `failed` `validation_runs` row with the error and raises
  `ValidationRunError`. The CLI commits that row and exits 1.
* A lifecycle refusal (`LifecycleError`) writes nothing except a failed paper assessment, which
  is kept as evidence. The DB triggers reject any direct-SQL bypass.
* Reports are immutable. A re-run creates a new report. A decision of `fail` rejects the
  version, which is terminal: research continues in a new Engine 05 version, and its OOS must
  not be one already evaluated for another version.
* A paused strategy has all its permissions revoked. Only a human resumes it, and that
  re-issues a fresh permission. Retire, reject and return-for-research also revoke.

## 7. Security and observability

* Actors are typed (`human:`, `system:`, `ai:`). The CLI cannot authenticate: the declared
  actor is recorded and audit-logged.
* Every report, approval, permission, revocation and assessment is written to `audit_logs`.
  Structured log events include `validation_completed`, `validation_failed`,
  `strategy_stage_changed` and `trading_permission_revoked`.
* Determinism: `random_seed` (default 1729) drives the perturbation, bootstrap CI and bootstrap
  drawdown. Identical inputs give identical reports
  (`test_full_report_is_reproducible_with_seed`).
* No network access and no AI calls. Market data come only from the stored, hash-verified
  datasets.

## 8. Usage (CLI)

```bash
uv run quantlab validation run --strategy BTC-001 --version 1.0.0 --stage methodology_review \
  --is-start 2023-03-01T00:00:00Z --is-end 2025-07-01T00:00:00Z \
  --oos-start 2025-07-01T00:00:00Z --oos-end 2026-11-30T00:00:00Z \
  --wf-train-bars 4380 --wf-test-bars 2190 --wf-step-bars 2190 --wf-embargo-bars 168 \
  --candidate cand_... --apply                 # exit 0 only on pass
uv run quantlab validation report --id vr_... [--json --metrics]
uv run quantlab validation list --strategy BTC-001 --version 1.0.0
uv run quantlab validation status --strategy BTC-001 --version 1.0.0
uv run quantlab validation run ... --stage paper_trading --apply --risk-policy default@1   # paper permission
uv run quantlab validation approve --strategy S --version V --to human_approval --actor human:alice --reason "..."
uv run quantlab validation approve --strategy S --version V --to controlled_live_eligible \
  --actor human:alice --reason "..." --risk-policy default
uv run quantlab validation pause|retire|reject|return --strategy S --version V --actor ... --reason ...
uv run quantlab validation resume --strategy S --version V --actor human:alice --reason ... [--risk-policy P]
uv run quantlab validation permissions --strategy S --version V [--active]
uv run quantlab validation paper-evidence --strategy S --version V
```

Python: `from quantlab.validation import run_validation, apply_report, approve, pause,
get_permission, DEFAULT_POLICY, ...` (see `__init__.py`).

## 9. Paper-trading evidence interface (Engine 07)

While a version holds a paper permission, Engine 07 must `contract_store.publish`:

* **`TradeOutcome`**, one per closed paper round trip:
  * `mode="paper"`
  * `strategy` = the permission's exact `strategy_id` + `strategy_version`
  * `entry_time` >= the approval to `paper_trading`
  * `net_pnl_quote` net of fees and funding
* **`StrategyHealthReport`**, periodic with consecutive `period`s since the paper approval:
  * `mode="paper"` and the same exact strategy version
  * `observed_metrics.max_drawdown`: cumulative paper max drawdown
  * `expected_metrics` from the validation report
  * `deviations[].z_score`
  * `status` (`healthy` / `watch` / `degraded` / `halted`)
  * `recommended_action`

`collect_paper_evidence` reads these by a JSONB containment filter. Records for other versions
or modes never count. A human `approve(..., "human_approval")` assesses them and stores a
`paper_trading_assessments` row that the approval references.

## 10. Real run (dev DB, real Binance USD-M BTCUSDT 1h/4h + funding, 2026-12-11)

* Split: IS 2023-03-01..2025-07-01, OOS 2025-07-01..2026-11-30.
* WF config: 4380/2190/2190, embargo 168.
* Seed: 1729.
* Engine 05 IS-only exploration runs and candidates were created first (each disclosed 1
  parameter trial).
* Actor: `system:engine06.validation` with `--apply`.

IS metrics, event-driven, net of fees, slippage and funding:

| Strategy | Exploratory | Methodology | IS Sharpe | IS PF | IS DSR | IS net return | IS MDD | trades | Outcome |
|---|---|---|---|---|---|---|---|---|---|
| BTC-001 trend | pass | **fail**: profit factor, DSR | 0.094 | 1.012 | 0.557 | +0.9% | 16.1% | 132 | rejected |
| BTC-002 mean-rev | pass | **fail**: Sharpe, PF, DSR | -2.78 | 0.656 | 0.000 | -91.6% | 92.5% | 1073 | rejected |
| BTC-003 breakout | pass | **fail**: Sharpe, PF, DSR | -1.08 | 0.788 | 0.060 | -67.9% | 75.1% | 590 | rejected |
| BTC-004 momentum | pass | **fail**: Sharpe, PF, DSR | -0.60 | 0.806 | 0.195 | -59.1% | 67.2% | 541 | rejected |
| BENCH-001 buy & hold | needs_more_research (1 trade < 30) | - | 1.41 | n/a | 0.986 | +309% | 38.7% | 1 | returned_for_research (a benchmark is not a tradable candidate) |

* No strategy reached OOS, so **the OOS window was not evaluated** by Engine 06 and remains
  usable as a holdout for future versions.
* The leakage checks passed for all strategies.
* Every report carries the warning `oos_not_viewed_in_exploration`: Engine 05's earlier
  full-period "report" backtests (2023-04..2026-12) already covered the OOS window. This
  weakens that holdout for these strategy families.
* No permission was issued.
* Report ids are in `validation_runs`, for example BTC-001 MR `vr_b5695d736bda467992a4dacfb9ab4db4`.

## 11. Test plan

The suite has 54 tests in `python/tests/validation`: 41 unit and 13 temp-DB integration tests
(`@pytest.mark.integration`). All strategies and market data in the tests are SYNTHETIC,
generated in `tests/validation/synthetic.py`. Run with:

```
cd python && uv run pytest tests/validation tests/foundation tests/architecture
```

## 12. Acceptance criteria

| Criterion | Evidence |
|---|---|
| Leaky strategy caught (fails) | `test_leakage.py::test_leaky_strategy_is_caught_and_fails`; honest strategies pass: `test_honest_strategy_passes_perturbation`, `test_perturbation_with_engine04_regime_recompute`; `test_perturb_future_leaves_the_past_untouched` |
| Same-bar execution / warm-up / split / dataset checks | `test_execution_on_signal_bar_is_detected`, `test_warmup_check`, `test_split_checks`, `test_dataset_check`; DB: `test_changed_split_is_a_blocking_finding`, `test_parameter_search_over_oos_is_blocking`, `test_dataset_hash_mismatch_fails` |
| Zero-cost backtest fails methodology | `test_methodology_robustness.py::test_zero_cost_backtest_fails_methodology`, `test_perpetual_without_funding_is_a_violation`; DB and lifecycle: `test_failing_report_cannot_promote_and_rejects` |
| DSR implemented and documented; multiple testing | Section 3 formula; `test_measures.py::test_psr_hand_computed`, `test_expected_max_sharpe_formula_and_monotonicity`, `test_deflated_sharpe_falls_with_more_trials`; `test_undisclosed_trials_fail_methodology`; `test_trial_disclosure_from_engine05_candidate` |
| Overfit strategy fails sensitivity and DSR | `test_overfit_strategy_fails_deflated_sharpe_and_sensitivity` (69 trials on noise, best IS Sharpe > 1) |
| OOS / walk-forward / purge-embargo, no look-ahead in selection | `test_fold_construction_rolling_anchored_embargo`, `test_selector_only_sees_train_data`, `test_grid_selector_picks_on_train_only`, `test_methodology_stage_never_touches_oos_data`, `test_truncate_data_drops_later_observations` |
| Cost stress, sensitivity, regime, drawdown and tail risk | `test_cost_stress_is_monotone_and_includes_2x`, `test_parameter_sensitivity_on_stable_strategy`, `test_regime_metrics_and_period_concentration`, `test_drawdown_measures`, `test_tail_risk_keys_and_values`, `test_bootstrap_max_drawdown_reproducible_with_seed`, `test_sharpe_ci_is_seeded_and_brackets_estimate` |
| Versioned gate policy with rationale; cumulative; decision rules | `test_policy.py` (7 tests) |
| Report persisted to `validation_runs` / `validation_metrics` / contract store / audit; append-only; failed runs recorded | `test_run_validation_persists_and_publishes`, `test_failed_run_is_recorded` |
| Reproducible with seeds | `test_full_report_is_reproducible_with_seed`, `test_bootstrap_max_drawdown_reproducible_with_seed` |
| No stage skipping (code + DB) | `test_no_stage_skipping` |
| AI approval impossible (code + schema + DB CHECK) | `test_ai_can_never_approve`; the AI paths in `test_full_promotion_path_permissions_and_revocation` |
| Human required for `human_approval` and `controlled_live_eligible`; paper evidence required | `test_full_promotion_path_permissions_and_revocation`; `test_paper.py` (5 tests) |
| Version mismatch rejected | `test_approval_is_tied_to_exact_version`; the guard's `permission_strategy_match` in `test_permission_rules_in_db_and_guard` |
| Paper permission automatic on `paper_trading`; live only after human; permissions pass `quantlab.risk.check_permission` | `test_full_promotion_path_permissions_and_revocation`, `test_permission_rules_in_db_and_guard` |
| Revocation on pause and retire; human-only resume | `test_full_promotion_path_permissions_and_revocation` |
| CLI | `test_cli.py::test_cli_commands` |
| Real run on real BTCUSDT data, honest outcomes | Section 10; rows in the dev DB `validation_runs` and `strategy_approvals` |

## 13. Known limitations

* The CLI actor is self-declared, not authenticated. API authentication is the API layer's job.
* DSR:
  * V falls back to the null approximation 1/(n-1) when fewer than 2 trial Sharpes exist.
  * Trials are counted per strategy version. Cross-family multiple testing (the lab tried 4
    families plus a benchmark) is not deflated.
* Per-regime turnover is not reported (None). Regime concentration uses the Engine 05 regime
  P&L breakdown.
* The strategy code-commit mismatch is a warning only, because development specs carry
  `-dirty` commits.
* The walk-forward stage uses fixed spec parameters unless a selector is passed in Python. The
  CLI has no selector option.
* A `fail` rejects the version, which is terminal by design. Borderline quality fails are not
  re-tried.
* Paper assessment depends on Engine 07 publishing the contracts described in section 9. It is
  untested against the real Engine 07, which was still in development.

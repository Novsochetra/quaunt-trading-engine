# Engine 03 - Market Research (`quantlab.research`)

Master plan §8, plus §5.2 (reproducibility) and §5.3 (look-ahead safety). The engine turns an
observation into a research question, a falsifiable hypothesis, a pre-registered experiment, a
reproducible statistical evaluation, a deterministic critique and an accepted / rejected /
inconclusive finding. Every step is stored, including failed and inconclusive work.

## Responsibility and boundaries

| Does | Does not |
|---|---|
| Knowledge base: questions, hypotheses, experiments, runs, metrics, critiques, findings, artifacts; lifecycle state machine; search. | Generate hypotheses or explanations with an LLM (the AI layer may *store* drafts; they need human review). |
| Point-in-time analysis frames from Engine 01 datasets (hash-verified), forward labels from bars after `t` only. | Fetch market data (Engine 01) or news (Engine 02). |
| Statistics (Welch, Mann-Whitney, bootstrap, block bootstrap, HAC/Newey-West, effect sizes, corrections, power), event studies, deterministic critic, pre-registered decision rule. | Backtest strategies, compute regimes (Engines 04/05 reuse the API below). |
| Markdown reports built only from stored records. | Mark anything as proven: evidence is labelled correlational; acceptance needs a human or the rule. |

Imports: `quantlab.market`, `quantlab.news`, `quantlab.common`, `quantlab.contracts`, numpy,
scipy, polars, psycopg. **Never `quantlab.ai`**. The architecture test enforces this.

## Module design

| Module | Purpose |
|---|---|
| `stats.py` | Pure statistics: `welch_t_test`, `one_sample_t_test`, `mann_whitney` (rank-biserial), `newey_west_cov`, `ols_hac`, `hac_mean_diff`, `hac_mean`, `hac_correlation`, `bootstrap_mean_diff`, `block_bootstrap_mean_diff` (circular, seeded), `bootstrap_ci`, `median_diff`, `cohens_d`, `hedges_g`, `adjust_pvalues` (none/bonferroni/holm/BH), `non_overlapping_mask`, `min_detectable_effect`, `sample_size_warnings`. |
| `features.py` | Feature resolution: every Engine 01 candle feature, higher-timeframe variants (`h4_*`, `d1_*`), research features `oi_base_change_24@1`, `oi_quote_change_24@1`, `funding_rate_last@1`; `register_research_features`. |
| `conditions.py` | Safe condition DSL (AST whitelist, compiled to polars). No `eval`. |
| `frames.py` | `MarketInputs`, `build_feature_frame`, `align_last_closed` (4H→1H: only the last *closed* 4H bar), `asof_values` (OI/funding as-of with tolerance), `add_forward_labels`, `build_analysis_frame`. |
| `analysis.py` | `analyze_conditional` (condition vs complement / zero / `where:` baseline; primary test + descriptive + robustness + period/regime splits), `analyze_regression` (OLS/correlation with HAC SE). |
| `event_study.py` | `run_event_study`: availability-time alignment, CAR vs unconditional / matched-random / same-hour-of-week baselines, tradable return, pre-event drift, volume and volatility changes; `condition_onsets`. |
| `lifecycle.py` | Stage machine `proposed → experiment_defined → evaluated → critiqued → accepted / rejected / inconclusive`. Re-test edges go back to `experiment_defined`. Accepted and rejected are terminal. |
| `data.py` | Resolve dataset ids/versions to `DatasetRef`s, classify roles, load hash-verified inputs. |
| `runner.py` | `run_experiment`: records commit, dataset hashes, seed and timings, plus `results_hash`. An exception becomes `status=failed`. |
| `critic.py` | Deterministic critic `research.critic@1` (rules below). |
| `decision.py` | Pre-registered rule `research.decision_rule@1`. |
| `repository.py` | All SQL; immutability and lifecycle checks; search. |
| `service.py` | `run_and_record`, `critique`, `decide` (decider gating), event-study request resolution. |
| `specs.py`, `studies.py` | JSON spec → contracts; the two pre-registered §8 example studies. |
| `report.py` | `experiment_report`, `finding_report` (markdown from stored records only). |
| `cli.py` | `quantlab research ...` |

## Data flow

```text
question-add -> hypothesis-add (falsifiable, measurable, directional; AI drafts need review)
  -> experiment (pre-registered: datasets@version+hash, condition, baseline, label, horizons,
     test, correction, seed, overlap handling, analysis/decision rule) [immutable]
  -> run: load hash-verified data -> PIT frame -> labels from t+1.. -> tests -> result + metrics
     (failed runs stored with the error)
  -> critique (deterministic; blocking issues stop acceptance)
  -> decide: rule (research.decision_rule@1) or human; never AI -> finding (+ finding critique)
  -> report / search
```

## Contracts

- Out: `ResearchQuestion`, `Hypothesis`, `ExperimentDefinition`, `ExperimentResult`,
  `ResearchCritique`, `ResearchFinding`. They are published to `contract_records` once immutable;
  mutable questions and hypotheses live only in the research tables.
- In: `DatasetRef` (Engine 01 `dataset_versions`) and `EventStudyRequest` (Engine 02). When a run
  is recorded, Engine 03 sets `event_studies.status` and `result_ref`.
- **Schema change:** `experiment_definition.schema.json` gained an optional `analysis` object
  (`split_by`, `n_bootstrap`, `ci_level`, `min_sample_size`, `decision_rule{primary_horizons,
  min_effect_size, min_sign_consistency}`), default `null`. It is backward compatible.
  `pnpm contracts:gen` was run.

## Database (`0300_research.sql`, `0301_research_insertion_order.sql`)

Tables:
- `research_questions`, `hypotheses`, `experiments`, `experiment_runs`, `experiment_metrics`
- `research_critiques`, `research_findings`, `research_artifacts`, `research_transitions`

Rules enforced in the database:
- Experiments, metrics, critiques, findings, artifacts and transitions are immutable (triggers).
- A run finishes exactly once.
- Runs, questions and hypotheses cannot be deleted.
- `origin='ai'` requires `ai_output_id`.

`0301` adds an identity `seq` column so that "latest run, critique or finding" is deterministic
when timestamps tie.

## Look-ahead and overlap safety

- A feature at bar `t` uses only bars with `close_time <= close(t)`. HTF values come from the last
  4H/1D bar closed at or before `close(t)`. OI and funding are taken as-of `observed_at` /
  `calc_time <= close(t)` within a tolerance; stale values are null.
- Labels use bars `t+1 .. t+h` only. A missing bar nulls the label; nothing is filled.
- Data after `time_range.end` is never used for labels.
- Overlapping labels (h > 1) require `newey_west` (HAC t, lag h−1), `non_overlapping` sampling,
  or a block bootstrap. Otherwise the critic raises `overlap.uncorrected`. A non-overlapping
  Welch/Mann-Whitney test is always reported as a secondary check.

## Critic rules (`research.critic@1`)

| Area | Rules |
|---|---|
| Look-ahead | `lookahead.feature_unknown`, `label_as_feature`, `condition_ref`, `label_kind` |
| Overlap and multiple testing | `overlap.uncorrected`, `multiple_testing.none`, `.family` |
| Experiment setup | `baseline.missing`, `seed.missing` |
| Hypothesis | `hypothesis.review`, `.falsifiable`, `.measurable`, `.direction` |
| Results | `result.failed`, `sample_size.small` (blocking below 10), `significance.no_test`, `regime.single_period` (leave-one-period-out or sign consistency) |
| Data quality | `data_quality.failed` |
| Findings | `causality.language` (blocking), `causality.evidence_type`, proof words, significance claimed without a significant test |

## Decision rule (`research.decision_rule@1`)

All tests of all of a hypothesis' experiments form one family. The family is corrected with the
declared method (Holm by default) at the smallest declared alpha.

| Outcome | Condition |
|---|---|
| **Accepted** | Every primary test is significant, in the expected direction, with \|effect\| ≥ min, sign consistency across periods ≥ min, and leave-one-period-out p ≤ alpha. |
| **Rejected** | A CI lies entirely in the wrong direction, or nothing is significant and every CI excludes the minimum effect. |
| **Inconclusive** | Everything else, including failed runs and blocking critiques. |

Human deciders can override the rule, with these limits:
- A human accept requires completed results, no blocking critique and a family-significant test.
- A disagreement with the rule is recorded in the finding.
- AI deciders are refused.

## Failure and recovery, security, observability

- Run errors are stored (`status=failed`, error text) and never dropped. They make the rule
  `inconclusive`.
- Dataset hash mismatches fail the run.
- Services never commit; the CLI wraps each command in a transaction.
- No network access. Conditions are parsed by an AST whitelist.
- Structured JSON logs `research.run.finished` with ids, status, sample size, duration and results
  hash. Audit rows are written for reviews and decisions.

## CLI

```bash
quantlab research question-add --title "..." --observation "..." --tags volatility,btc
quantlab research hypothesis-add --file hyp.json
quantlab research experiment-run --file exp.json --critique     # or --experiment-id exp_...
quantlab research critique --target result:res_...
quantlab research finding-decide --hypothesis hyp_... --rule
quantlab research finding-decide --hypothesis hyp_... --human alice --conclusion rejected --summary "..."
quantlab research search --status tested --tag volatility --text "open interest"
quantlab research report --finding fnd_... [--out file.md --store]
quantlab research event-study --requests esr_... --hypothesis hyp_... --end 2026-12-01
quantlab research study-run --name vol_compression|oi_trend [--rerun --no-decide]
```

## Real study results (BTCUSDT, 2023-01-01 → 2026-12-01, pre-registered in `studies.py`)

The definitions were fixed before the runs and were not tuned afterwards. Every variant was run
and is stored. All tests are one-sided HAC t (Newey-West lag h−1) with Holm correction, alpha
0.05, seed 20261211. Code commit `4569970…-dirty`.

**1. Volatility compression → expansion (spot 1h).** Compression is Engine 01
`vol_compression_flag@1`: RV24 in the bottom 20% of its trailing 720 bars. 6,914 compressed bars
are compared with 25,868–25,892 others.
- *Relative* (`ln(RV fwd / RV trailing)`): **accepted by the rule**. At h=24, diff +0.594,
  g=1.17, p≈2e-149, stable in all 4 years. **This is largely mechanical mean reversion of
  volatility** (bars are selected for low trailing RV), as pre-registered in its limitation.
- *Absolute* (forward RV level): **rejected**. Forward RV after compression is *lower*: at h=24,
  diff −0.092, g=−0.43, CI entirely negative, every year. Volatility clusters.

Holm across all 4 tests of the question changes nothing. Honest reading: compression predicts a
rise *relative to its own depressed level*, not higher volatility than usual. "Calm before the
storm" is not supported in absolute terms.

**2. Rising OI during a bullish 4h trend (USD-M perp 1h).** The trend is `h4_dist_sma_50 > 0`
and `h4_sma_slope_50 > 0`, with OI rising over 24 bars (base units). 7,160 bars are compared with
6,684 bullish bars where OI did not rise, at horizons 1/4/12/24h.
- **Inconclusive.** No horizon is significant (p 0.73–0.96). Point estimates are slightly
  *negative* (g −0.02…−0.07), and sign consistency across years is 0.5.
- The rule did not reject, because the CIs include the 0.05 minimum effect.

Findings `fnd_c33d11ba…` (accepted), `fnd_0c826970…` (rejected) and `fnd_3554bfbd…`
(inconclusive) and their reports are stored as artifacts. Rule decisions have `review_status:
draft` until a human reviews them.

Reproducibility on real data: re-executing both experiments from the stored definitions gave the
identical `results_hash` (`f369b4ec…`, `be74ec25…`).

## Acceptance criteria (§8) with evidence

| Criterion | Evidence |
|---|---|
| Every hypothesis is falsifiable and measurable | Critic rules `hypothesis.falsifiable/measurable/direction`: `test_data_quality_and_hypothesis_rules`. `register_experiment` refuses unreviewed AI drafts: `test_ai_hypothesis_requires_human_review`. |
| Experiments are reproducible | `test_same_definition_same_data_identical_numbers`; the run2 == run1 store round-trip in `test_full_lifecycle_planted_effect_accepted`; `test_bootstrap_seeded_reproducible_and_ci_contains_diff`; real-data re-execution above. Commit, dataset hashes, seed and timings are recorded per run. |
| Baselines are included | Complement / zero / `where:` baselines: `test_where_baseline_zero_baseline_and_splits`. Event baselines: `test_planted_post_event_jump_detected_and_pre_drift_measured`. Critic `baseline.missing`: `test_lookahead_rules` / `test_clean_experiment_has_no_blocking_issues`. |
| Sample size and uncertainty are reported | n, CIs, effect-size CIs, MDE and power warnings: `test_min_detectable_effect_close_to_statsmodels`, `test_result_rules_sample_size_failure_and_single_period`, `test_incomplete_windows_excluded_and_single_event_descriptive`. |
| Multiple testing is considered | `test_pvalue_adjustment_matches_statsmodels`, `test_rule_family_correction_across_variants`, `test_overlap_and_multiple_testing_rules`, `test_overlapping_labels_naive_test_overstates_significance`. |
| Findings distinguish correlation from causation | `test_finding_rules_causal_language_proof_and_evidence_type`; findings are `correlational` with a fixed limitation (`test_full_lifecycle_planted_effect_accepted`). |
| Failed and inconclusive experiments are retained | `test_failures_are_recorded_not_raised`, `test_failed_runs_are_retained_and_block_decisions`, `test_rule_failed_results_inconclusive`; DB triggers forbid deletion. |
| No AI-generated explanation is automatically marked as proven | `test_ai_hypothesis_requires_human_review`; AI decider refused in `test_full_lifecycle_planted_effect_accepted`; acceptance gated in `test_human_decisions_are_gated`; DB check `origin='ai' ⇒ ai_output_id`. |
| Look-ahead safety (§5.3) | `test_perturbing_future_bars_never_changes_features_at_t` (property test), `test_htf_alignment_uses_only_last_closed_4h_bar`, `test_forward_labels_use_only_future_bars`, `test_time_range_truncates_future_data_for_labels`, `test_alignment_event_inside_bar_and_on_boundary`. |
| Stats correctness | Checked against scipy/statsmodels: `test_welch_matches_scipy_and_ci_formula`, `test_hac_matches_statsmodels`, `test_one_sample_and_mann_whitney_match_scipy`. Planted effect detected and null not: `test_planted_effect_is_detected`, `test_no_effect_not_detected_at_alpha`. |

## Known limitations

- Only conditional-forward-return, regime-conditional, regression/correlation and event-study
  methods are implemented. Other `method` values fail the run with "not implemented".
- Regime splits use a supplied column. Engine 04 labels are not wired in yet.
- `data.py` reads datasets through `DatasetStore` directly, not `quantlab.market.loader`. The
  result is equivalent and hash-verified.
- The rule's leave-one-period-out check needs at least 2 periods; the minimum effect is
  standardised (Hedges g).
- The decision rule and the critic are heuristics. Human review remains the authority.

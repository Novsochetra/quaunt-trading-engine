# Engine 04 - Market Regime (`quantlab.regime`)

Master plan §9 (+ §5.3 look-ahead safety, §13 `MarketRegime`, §14 regime tables).

## 1. Responsibility and boundaries

Describe the market environment of every **closed** candle with measurable, point-in-time
features, keep the history of classifications and transitions, and evaluate the labels out of
sample. The rule-based baseline is the default model; k-means, Gaussian mixture and a Gaussian HMM
are research alternatives fitted strictly walk-forward.

* Imports only `quantlab.market` (canonical frames, metrics, public loader), `common`, `contracts`
  (`tests/architecture/test_boundaries.py`). No `research` dependency was needed (Newey-West is
  implemented in 15 lines), never `ai`.
* Produces `MarketRegime` contracts (consumers: Engines 03, 05, 07). Does not trade, does not
  produce signals, does not claim that a regime predicts returns.
* Labels are *initial research categories*, not market truths. `unknown` is a first-class answer.

## 2. Module design

| Module | Content |
|---|---|
| `features.py` | Module 1 Feature Normalization: `FeatureConfig`, `build_features`, `trailing_percentile`, `rolling_zscore`, `REGIME_FEATURES` (`FeatureSpec`s `regime_*@1`), `register_regime_features`. |
| `labels.py` | Contract vocabularies, `combine_label`, `ModelSpec` (id/version/type/params + `params_hash`), liquidity thresholds, `assemble` (standard output frame). |
| `rules.py` | Module 2 Rule-Based Baseline: `RuleConfig` (documented thresholds), Schmitt-trigger `hysteresis_states`/`binary_hysteresis`, `dwell_filter`, `classify_rules`, `rule_confidence`. |
| `statmodels.py` | Module 3 Regime Model: walk-forward `classify_statistical` for k-means / GMM / HMM, `map_states`, causal HMM `forward_filter`, `StatConfig`. |
| `classify.py` | `classify(features, model)`, `classify_candles(...)`, `model_spec`. |
| `transitions.py` | Module 5 Transition Detector: `detect_transitions`, `stability`, `transition_matrix`. |
| `analysis.py` | Module 7 Performance Analyzer: forward outcomes, per-label stats (Newey-West t), volatility/trend separation, per-period stability, `compare_models`, `evaluate`. |
| `data.py` | `load_inputs` via `quantlab.market.loader` (as-of, full history). |
| `store.py` | Module 6 Historical Regime Store + `MarketRegime` publication, loaders (`load_observations`, `load_transitions`, `latest_regime`). |
| `service.py` | Pipeline `run_classification` (load -> features -> classify -> store -> publish -> run record). |
| `cli.py` | `quantlab regime classify / latest / compare-models / stats`. |

Module 4 (Confidence and Uncertainty) is implemented inside the classifiers (see §6).

## 3. Data flow

```text
Engine 01 datasets (DatasetStore, hash-verified, as_of=end, full history from first bar)
  candles 1h + native 4h (else resampled 1h->4h, complete groups only)
  funding_rates (calc_time), open_interest 5m (observed_at), book_depth daily (optional)
        | build_features (point-in-time; missing bars kept as null rows, never filled)
        v
features frame -- classify(model) --> label frame (one row per bar; unknown in warm-up/gaps)
        | window [start, end) on open_time
        v
regime_models / regime_observations / regime_transitions / regime_runs + contract_records(MarketRegime)
```

Labels are always computed on the **whole stored history up to `end`** and then windowed, so a
bar's label never depends on the requested window (warm-up, hysteresis state and walk-forward
anchors are identical in every run). Appending new bars never changes stored labels (tested).

## 4. Features (all `regime_<name>@1`, registered as `FeatureDefinition`s)

`sigma_bar_t = realized_vol_168_t / sqrt(B)` (per-bar std of log returns over one week; `B` = bars
per year). Scores are ~N(0,1) under a driftless random walk, which gives thresholds a meaning.

| Column | Definition | Dimension |
|---|---|---|
| `trend_score_base` | `ln(c_t / sma_200_t) / (sigma_bar_t * sqrt(200/3))` (random-walk std of price minus its n-bar mean is `sigma*sqrt(n/3)`) | trend (1h) |
| `trend_score_ctx` | same on the **last closed** 4h bar (`ctx.close_time <= close_time_t`, as-of join, max age one 4h interval): `ln(C/sma_50)/(sigma_4h*sqrt(50/3))` | trend (4h context) |
| `momentum_score_24` | `ln(1+roc_24) / (sigma_bar * sqrt(24))` | momentum |
| `rv_72` | `realized_vol_72` (annualised, Engine 01 metric) | volatility level |
| `rv_pctile` | share of the previous 2,160 `rv_72` values (90 days) `<=` current; >= 90 % of window non-null | volatility |
| `rv_zscore` | trailing z-score of `ln rv_72` over the 2,160 bars ending at t | volatility (stat models) |
| `depth_1pct_quote`, `depth_pctile` | bid+ask notional within 1 % (latest bookDepth obs within 1 bar), percentile vs previous 720 bars | liquidity |
| `funding_rate`, `funding_rate_zscore` | last funding with `calc_time <= close_time` (stale > 9 h -> null); z vs previous 90 events | derivatives |
| `open_interest_change_pct` | `100*(OI(t)/OI(t-24h)-1)`, both obs <= 15 min old | derivatives |

**Warm-up** (`FeatureConfig.warmup_bars`): `max(72+1+2160, 200, 169, 25, (169+1)*4) = 2,233`
1h bars (~93 days) from the first bar of the dataset. Rows inside it get `in_warmup = true` and
label `unknown`. A missing bar is a null row; every window touching it is null (Engine 01
metrics) so nearby rows become `unknown` instead of being guessed.

## 5. Models

### 5.1 Rule baseline `regime_rules@1.0.0` (default)

* Trend score = weaker of the two agreeing scores (`min` if both > 0, `max` if both < 0, else 0).
  Bullish when >= **1.0** (enter), stays bullish while >= **0.5** (exit); bearish mirrored; else
  neutral. Rationale: 1 null-sd on both horizons; the exit band halves the level.
* Volatility state: `rv_pctile` >= **0.70** high (exit < 0.60), <= **0.30** low (exit > 0.40), else
  normal (~terciles of the trailing quarter).
* Combined label = trend x binary vol bucket: high if `rv_pctile` >= 0.5 with a **+-0.05** band
  (the six combined labels have no "normal" volatility). Neutral trend -> `sideways_*`.
* Momentum: `momentum_score_24` >= **0.5** positive / <= -0.5 negative (exit 0.25).
* Liquidity: depth percentile <= **0.05** stressed, <= **0.20** thin, else healthy;
  **`unavailable`** whenever no depth measurement exists (never inferred from volume).
* Derivatives positioning is reported as values (`funding_rate_zscore`,
  `open_interest_change_pct`, status `derived`/`unavailable`) and never turned into a label.
* Damping: hysteresis bands (above) + **minimum dwell 3 bars** per dimension (a new state must be
  seen on 3 consecutive closes). Both are causal; unknown resets the state machines.

Thresholds were fixed a priori from the null-model meaning of the scores and were **not tuned on
the BTC data**. Any non-default config gets its own model id (`regime_rules_custom_<hash>`).

### 5.2 Statistical models `regime_kmeans|gmm|hmm@1.0.0`

Inputs: `trend_score_base, trend_score_ctx, momentum_score_24, rv_zscore`. Walk-forward:
anchor `a` = first usable row; refits at `a + 4380 + k*720` bars (6-month rolling training
window, monthly refit); a fit uses only usable rows in `[r - 4380, r)`, standardised with
training mean/std, and predicts `[r, r+720)`. Blocks with < 2,000 usable training rows stay
`unknown`. Seeds: `seed=7` (k-means `n_init=10`, GMM `n_init=3`, full covariance, HMM full
covariance, `max_iter=200`). Fits run with native thread pools limited to 1 (speed and
bit-reproducibility). States: 6 (k-means, GMM), 4 (HMM).

**State -> label mapping** from the fitted state means (training data only, no forward
returns): mean of the two trend scores >= 0.5 bullish / <= -0.5 bearish / else sideways; mean
`rv_zscore` >= 0 high-vol bucket; vol state high/low beyond +-0.25; momentum likewise. The same
minimum dwell (3) is applied to the mapped dimensions.

**HMM inference = forward filter** `P(s_t | x_1..x_t)` run from the start of the training window
through the block (`forward_filter`); verified equal to hmmlearn's posterior at the last row of
every prefix, and different from the smoothed posterior. Viterbi / forward-backward are never
used for prediction.

## 6. Confidence and uncertainty

| Model | `confidence` | `confidence_calibrated` |
|---|---|---|
| rules | distance of the trend score / vol percentile to the nearest threshold, scaled by the hysteresis band (trend) or 0.25 (vol), clipped to [0,1], min over the two - an **uncalibrated score, not a probability** | false |
| k-means | assignment margin `1 - d1/d2` (uncalibrated) | false |
| GMM / HMM | posterior probability mass of the emitted label (sum over states mapped to it; HMM: filtered) | false |

No calibration test is possible in a meaningful way: regimes are latent and have no observable
ground truth to build a reliability diagram against, so every record says `false` and the
provenance notes repeat that the score is not calibrated. `unknown` rows have `confidence = null`.

## 7. Contracts and DB tables

* Out: `MarketRegime` (schema unchanged, 1.0.0). `regime_id = deterministic_id("regime",
  instrument_id, timeframe, model_id, model_version, feature_timestamp)`; `feature_timestamp` =
  `close_time` of the last bar used; `features` = all 11 feature columns as `MetricValue`s with
  `feature_ref` and status (`derived`/`observed`/`unavailable`, null when unavailable);
  provenance lists dataset refs (`<dataset_id>@v<version>` + content hash) and the params hash.
* In: Engine 01 datasets through `quantlab.market.loader` (`DatasetRef`s recorded).
* Migration `db/migrations/0400_market_regime.sql`:
  `regime_models` (immutable registry: params JSON + hash, feature refs, code commit),
  `regime_observations` (PK instrument/timeframe/model/version/feature_timestamp; labels, states,
  derivatives values, confidence, features JSON, `content_hash`, `run_id`),
  `regime_transitions` (from/to, previous start, previous dwell, gap bars),
  `regime_runs` (one row per run incl. failed runs, counts, dataset refs, summary).
  All four are append-only (trigger `forbid_mutation`).

## 8. Failure and recovery

* Idempotent: re-running a window inserts nothing new (rows, transitions, contracts). Recomputed
  rows whose **candle-derived** content (labels, trend/volatility/momentum states, confidence,
  core features) differs from the stored rows raise `RegimeConflictError` - history is never
  rewritten (fix the data or bump the model version). Registering a model id/version with
  different params also raises.
* Late-arriving optional data (funding is published as monthly archives, bookDepth daily, open
  interest daily) is **not** back-filled into stored rows and does not conflict: a stored row is
  the point-in-time record of what was known when it was first classified
  (`test_late_optional_data_does_not_conflict`). Re-classifying with a new model version picks
  the new data up.
* Each run is one transaction (savepoint); on failure nothing is written except a
  `regime_runs` row with `status='failed'` and the error.
* Missing base candles -> `DatasetNotFoundError` (CLI exit 1). Missing optional inputs are listed
  in `unavailable_inputs` and produce `unavailable` fields.
* `latest` warns when the newest stored candle is older than the last closed interval.

## 9. Security and observability

No secrets, no network. Structured logs (`regime run` / `regime run failed` with run id and
counts). Every run is auditable in `regime_runs` (dataset refs, code commit, summary stats).

## 10. Usage

```bash
quantlab db migrate
quantlab regime classify --timeframe 1h --start 2023-01-01 --end 2026-12-11 --model rules
quantlab regime classify --timeframe 1h --start 2023-01-01 --model hmm            # end = now
quantlab regime latest --model rules            # classify + publish the latest closed candle
quantlab regime latest --stored                 # print the latest stored MarketRegime
quantlab regime compare-models --start 2023-01-01 --output report.json [--store] [--verbose]
quantlab regime stats --model rules --start 2025-01-01 --output stats.json
```

```python
from quantlab.regime import build_features, classify, load_observations, latest_regime
feats = build_features(candles_1h, "1h", context=candles_4h, funding=funding, open_interest=oi)
res = classify(feats, "rules")          # ClassificationResult(frame, model, feature_config, diagnostics)
res.frame  # open_time, close_time(=feature_timestamp), regime_label, trend_state, volatility_state,
           # momentum_state, liquidity_state, confidence, confidence_calibrated, derivatives_status,
           # in_warmup, raw_label, close, model_id/version/type + feature columns
obs = load_observations(conn, "binance:usdm_perp:BTCUSDT", "1h", "regime_rules", as_of=t)
```

## 11. Real run - BTCUSDT USD-M perpetual, 1h with 4h context

Data (dev DB, Engine 01, all v1): `candles.binance.usdm_perp.BTCUSDT.1h` (34,560 bars,
2023-01-01 -> 2026-12-10 23:00 open, no gaps), native `...4h` (8,640), `funding_rates` (4,290 events,
archive ends 2026-11-30 -> funding `unavailable` for later bars), `open_interest.5m` (414,587 obs).
No bookDepth datasets were ingested, so **liquidity is `unavailable` for every bar** (by design,
not guessed). Commands: `quantlab regime compare-models --start 2023-01-01 --end 2026-12-11` and
`quantlab regime classify ... --model rules|hmm` (stored, see below).

### Model comparison on the common out-of-sample window

Common window = bars where all four models have a label: 27,947 bars (2023-10-03 13:00 ->
2026-12-10 23:00). Statistical models start after 93 days of feature warm-up + 6 months of
training; every statistical label is out-of-sample by construction (39 walk-forward refits each,
all GMM/HMM fits converged). Forward outcomes are measured after the label's close.

| Model | switches / 1000 bars | mean / median dwell (bars) | runs <= 3 bars | agreement with rules (kappa) | fwd 24h vol high/low ratio |
|---|---|---|---|---|---|
| **rules** (default) | **16.1** | **61.8 / 44** | **3.3 %** | 1.00 | 1.30 |
| HMM (4 states, filtered) | 18.2 | 54.9 / 32 | 5.3 % | 0.50 (0.37) | 1.31 |
| k-means (6) | 30.2 | 33.1 / 18 | 8.1 % | 0.57 (0.46) | 1.29 |
| GMM (6) | 34.5 | 28.9 / 13 | 14.4 % | 0.55 (0.42) | 1.32 |

Label distribution on the common window (share of bars):

| Model | bull/low | bull/high | bear/low | bear/high | side/low | side/high |
|---|---|---|---|---|---|---|
| rules | 8.6 % | 10.6 % | 3.9 % | 12.3 % | 35.6 % | 28.9 % |
| HMM | 17.8 % | 13.9 % | 3.0 % | 20.2 % | 27.3 % | 17.9 % |
| k-means | 14.5 % | 14.9 % | 5.2 % | 19.0 % | 26.2 % | 20.2 % |
| GMM | 11.3 % | 13.3 % | 6.4 % | 13.8 % | 35.2 % | 20.0 % |

Forward 24h log return after trend labels (bps, Newey-West t, common window):

| Model | bullish | bearish | sideways |
|---|---|---|---|
| rules | +19.7 (t 1.51) | +5.2 (t 0.27) | +0.3 (t 0.05) |
| HMM | +18.9 (t 2.00) | -9.9 (t -0.72) | +2.5 (t 0.30) |
| k-means | +14.9 (t 1.40) | -9.3 (t -0.65) | +5.7 (t 0.81) |
| GMM | +13.6 (t 1.22) | +1.8 (t 0.12) | +2.0 (t 0.28) |

Per year (rules, full sample incl. warm-up in 2023): switches/1000 bars 17.3 / 18.1 / 14.6 / 15.1
(2023-2026); volatility separation (fwd vol high/low) **0.96** / 1.28 / 1.30 / 1.41; HMM 1.15 /
1.15 / 1.28 / 1.45. Rules per-label fwd 24h means range -0.0 .. +38 bps with only
`bullish_high_vol` at |t| > 2 (t 2.15); HMM `bullish_high_vol` +44.7 bps (t 2.73).

Hysteresis/dwell measured on the real data (rules, combined label, full sample):

| Damping | switches / 1000 | mean dwell | runs <= 3 bars |
|---|---|---|---|
| none (`hysteresis=False, min_dwell=1`) | 34.4 | 29.1 | 33.3 % |
| hysteresis only | 16.4 | 60.9 | 4.3 % |
| hysteresis + dwell 3 (default) | 16.2 | 61.5 | 3.8 % |
| hysteresis + dwell 6 | 15.9 | 62.9 | 3.3 % |

(Momentum alone: 138 -> 61 switches/1000 bars with the default damping; it is reported as a
dimension but not part of the combined label.)

### Honest reading

* **Volatility labels carry out-of-sample information**: bars labelled high-vol are followed by
  ~30 % higher realized volatility over the next 24 h for every model - but **not in 2023 for the
  rules** (ratio 0.96) and only weakly for the HMM (1.15); the effect is volatility clustering, not
  a discovery.
* **Trend labels do not predict returns** in any statistically defensible way: across 4 models x 6
  labels x 2 horizons (48 tests) the largest |t| is 2.73, below a Bonferroni threshold (~3.3),
  and signs flip between years (e.g. rules bullish +35 bps in 2024, -29 bps in 2026). Labels
  describe the environment; they are not signals.
* The statistical models are **less stable** (k-means/GMM switch about twice as often, many
  short runs), less interpretable (state meanings change between monthly refits; e.g. HMM
  produced `bearish_low_vol` states in only 3 of 39 refits) and agree with the rules only about
  half of the time (kappa 0.37-0.46). The HMM is the closest competitor in stability but adds no
  measurable out-of-sample benefit. **Decision: the rule baseline stays the default model.**

### Stored history (dev DB)

`quantlab regime classify --model rules|hmm --start 2023-01-01 --end 2026-12-11` stored, per
model, 34,560 observations (feature timestamps 2023-01-01 01:00 -> 2026-12-11 00:00) and 34,560
`MarketRegime` contracts; transitions: rules 525, HMM 508 (runs took 182 s / 226 s, dominated by
row-by-row contract validation). Re-running the rules window inserted 0 observations, 0
transitions and 0 contracts (idempotent, no conflict); `quantlab regime latest` re-published
nothing new and returned the stored 2026-12-11T00:00Z record (`sideways_high_vol`, trend
neutral, volatility high, momentum negative, liquidity unavailable, derivatives `derived` from
open interest only - funding archive not yet published for December, confidence 0.197
uncalibrated). Rules coverage 93.5 % (6.5 % = the 2,233-bar warm-up; there are no gaps).

## 12. Test plan (all in `python/tests/regime/`, SYNTHETIC data generated in-process)

* `test_features.py` (13): formulas, warm-up, past-only percentile, missing bars never filled,
  last-closed-4h-bar context, funding/OI point-in-time + staleness, liquidity, no-look-ahead
  property test (Hypothesis: random cut, perturb future, plus truncation equivalence).
* `test_rules.py` (14): Schmitt trigger, binary band, dwell filter (Hypothesis properties incl.
  causality), combined trend score, labels/warm-up, unavailable liquidity/derivatives,
  hysteresis/dwell reduce switching (measured), confidence semantics, no-look-ahead property test,
  reproducibility, model identity.
* `test_statmodels.py` (18): no look-ahead (perturbed future) and truncation equivalence for
  k-means/GMM/HMM, seed reproducibility, walk-forward schedule, data gaps / skipped refits -> unknown, mapping
  from training only, forward filter == prefix posterior (not smoothed), confidence semantics.
* `test_transitions_analysis.py` (7): transitions, stability, transition matrix, forward outcomes
  with gaps, Newey-West, per-period and model comparison.
* `test_store_integration.py` (8, `integration`): idempotent storage + contracts + latest/as-of,
  appended data does not rewrite history, late optional data neither back-filled nor conflicting,
  conflicting history rejected, immutable model registry, append-only tables, HMM run with
  derivatives, CLI (own temp DB).

## 13. Acceptance criteria (§9) - evidence

| Criterion | Evidence |
|---|---|
| No future information is used | Features: `test_features_have_no_look_ahead` (perturbed future + truncation), `test_context_uses_last_closed_bar_only`, `test_funding_point_in_time_and_stale_unavailable`, `test_trailing_percentile_matches_bruteforce_and_is_past_only`. Rules: `test_rules_no_look_ahead`, `test_dwell_filter_properties`. Stat models: `test_no_look_ahead_perturbed_future[kmeans/gmm/hmm]`, `test_truncation_equivalence[...]`, `test_mapping_uses_training_window_only`, `test_walk_forward_schedule_and_warmup`, `test_forward_filter_equals_prefix_posterior`. Storage: `test_appending_data_does_not_rewrite_history`. |
| Labels are reproducible | `test_reproducible`, `test_reproducible_with_seed[...]`, idempotent re-run in `test_pipeline_stores_idempotently_and_publishes_contracts`, `test_changed_history_is_rejected`; model params hashed in `regime_models` (`test_model_registry_is_immutable`, `test_model_identity_tracks_config`). |
| Confidence calibrated or clearly marked uncalibrated | `confidence_calibrated=false` everywhere + provenance note: `test_confidence_is_uncalibrated_score_in_unit_interval`, `test_confidence_semantics`, contract checks in `test_pipeline_stores_idempotently_and_publishes_contracts` and `test_hmm_run_with_derivatives`. |
| Regime transitions are measurable | `regime_transitions` table, `detect_transitions`/`stability`/`transition_matrix` (`test_detect_transitions`, `test_stability_metrics`, `test_transition_matrix_adjacent_known_only`), switch rates and dwell in §11, `test_hysteresis_and_dwell_reduce_switching`. |
| Performance evaluated across historical periods | `analysis.by_period` / `evaluate` / `compare_models` (`test_evaluate_by_period_and_compare`, `test_forward_stats_and_vol_separation`), real per-year results in §11. |
| Unknown or ambiguous conditions allowed | `test_labels_valid_and_warmup_unknown`, `test_missing_bar_never_filled`, `test_insufficient_training_rows_leave_block_unknown`, `test_missing_liquidity_and_derivatives_unavailable`; liquidity `unavailable` on the real run. |

Quality gate (run 2026-12-11): `ruff check` + `ruff format --check` clean for the regime
package and tests, `mypy src` strict: no issues; `pytest tests/regime tests/foundation
tests/architecture`: 104 passed (60 regime tests incl. 8 integration).

## 14. Known limitations

* Liquidity is `unavailable` on the real history until Engine 01 ingests bookDepth (the code path
  is tested on synthetic depth). Funding is `unavailable` after the last published monthly archive.
* Thresholds and window lengths are defaults designed for 1h bars; other timeframes reuse the bar
  counts (4h -> 2,160 bars = 360 days of percentile history).
* Labels are computed from the first bar of the stored dataset; if Engine 01 ever *prepends*
  older history, hysteresis paths and walk-forward anchors can change -> `RegimeConflictError`
  (bump the model version and reclassify). Appending is safe.
* Rule confidence is a heuristic score; stat-model posteriors are model-internal. Neither is
  calibrated (no observable ground truth).
* Statistical model state meanings vary between refits; the mapping is deterministic but coarse.
* Contract publication is row-by-row (~4 ms each; full 1h history ~2-3 min per model).

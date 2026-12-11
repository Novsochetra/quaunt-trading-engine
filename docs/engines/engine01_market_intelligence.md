# Engine 01 - Market Intelligence (historical ingestion, metrics, quality: `quantlab.market`)

Master plan §6. This document covers the Python package `quantlab.market` (everything except
`quantlab.market.live`, which has its own document: `engine01_live_collector.md`).

## Responsibility and boundaries

| Does | Does not |
|---|---|
| Download Binance public archives (`data.binance.vision`) with CHECKSUM verification and a local verified cache; read recent closed candles and depth from spot REST (`data-api.binance.vision`); USD-M REST (`fapi`) behind the same interface. | No API keys, no account or order endpoints, no trading decisions. |
| Ingest candles (1m..1d; 1h and 4h are the defaults), aggTrades, bookDepth, funding, open interest, mark/index/premium-index klines into immutable versioned Parquet datasets (raw and normalized layers kept separate). | Never fills or interpolates missing observations. A gap the sources cannot fill stays a gap and is reported. |
| Gap detection and backfill, `ingestion_jobs` records, API error log, data quality reports (table + `DataQualityReport` contract). | No live WebSocket collection (that is `quantlab.market.live` + `ts/market-collector`). |
| Market metrics (Polars) with registered, versioned `FeatureDefinition`s; derived metrics dataset; `MarketSnapshot`, `DerivativesSnapshot`, `OrderBookSnapshot`, `MarketDataReference`. | No regime or signal logic: downstream engines consume the loader API. |
| A read-only loader API (`quantlab.market.loader`) for downstream engines. | No liquidation data: Binance publishes none in the archive, the stream is blocked here, so liquidations are always `unavailable`. |

## Module design

| Module | Purpose |
|---|---|
| `instruments.py` | `Instrument` (venue, market type, symbol), instrument ids (`binance:spot:BTCUSDT`, `binance:usdm_perp:BTCUSDT`), dataset id naming `<kind>.binance.<market>.<SYMBOL>[.<suffix>]`, source ids, timeframe checks. |
| `adapters/http.py` | `HttpClient`: retry with exponential backoff (0.5 s * 2^n, cap 30 s) on transport errors, 418/429 (honours `Retry-After`) and 5xx; other statuses raise at once (451 is not retried). Tracks Binance used weight (`x-mbx-used-weight-1m`) and pauses until the next minute above a soft limit. Every failed attempt is recorded as an `ApiError`. Injectable transport, sleep, clock. |
| `adapters/archive.py` | `BinanceArchiveClient`: archive paths (spot/futures, daily/monthly, klines/aggTrades/fundingRate/metrics/bookDepth/markPrice/indexPrice/premiumIndex), parallel `fetch_many`, SHA-256 check against the `.CHECKSUM` file, one refetch on mismatch, cache `<data_dir>/raw_archives/data.binance.vision/<path>` (read-only files, re-verified on every read; a corrupted cache file is refetched). |
| `adapters/rest.py` | `RestMarketAdapter` protocol; `BinanceSpotRest` (`/api/v3`: klines incl. paging, depth, time, exchangeInfo) and `BinanceFuturesRest` (`/fapi/v1`: same plus funding history, open interest, premium index). Futures base URL from `QUANTLAB_BINANCE_FAPI_BASE_URL` (default `https://fapi.binance.com`, which returns 451 here). |
| `parsing.py` | CSV reading with header detection (spot archives have none, futures archives do), ragged/short rows, epoch unit detection (ms vs µs: spot archives are µs from 2025-01-01), JSON rows to raw string frames. |
| `candles.py` | Canonical candle schema, `normalize_klines` (alignment, close-time boundary, positivity, OHLC consistency, volumes; unclosed candles dropped), duplicate handling, `merge_series` (first write wins, conflicts reported), grid/gap helpers, resampling and candle comparison. |
| `series.py` | Full-series immutable versions on top of `DatasetStore`, `MarketDataReference` publication (deterministic id per dataset version). |
| `collector.py` | `MarketContext`, archive day/month planning, `collect_klines` (archive first, REST for still-missing recent runs, clock drift vs server time), `ingest_candles`, `detect_gaps`, `backfill_candles`, `resample_check`, `publication_horizon`. |
| `trades.py` | aggTrades normalization (aggressor side from `is_buyer_maker`), per-day datasets, bar aggregates (buy/sell volume, VWAP, trade counts, flow imbalance). |
| `orderbook.py` | `LocalOrderBook`: Binance diff-depth procedure for spot (`U`/`u`) and USD-M (`pu`), resync, book metrics, `OrderBookSnapshot` builder, bookDepth parsing and imbalance. |
| `book_collector.py` | REST depth snapshot to `OrderBookSnapshot`; bookDepth archive ingestion. |
| `derivatives.py` | Funding, open interest (from `metrics`), mark/index/premium klines, basis, `DerivativesSnapshot`. |
| `metrics.py` | `compute_metrics` (Polars + NumPy) on a regular grid; trailing percentiles; seeded recursive averages. |
| `features.py` | `FeatureSpec` catalogue and `register_features` (feature_definitions table + `FeatureDefinition` contracts). |
| `quality.py` | Data quality monitor checks, `build_report`, `assess_candles`, `assess_series`, `persist_report`. |
| `jobs.py` | `ingestion_jobs` rows and `market_api_errors`. |
| `snapshot.py` | Derived metrics dataset and `MarketSnapshot`. |
| `loader.py` | Public read API (below). |
| `cli.py` | `quantlab market ...` commands. |

Functions never commit; the CLI owns transactions (commit on success; on failure rollback, record a
`failed` job in a fresh transaction, commit, return exit code 1).

## Data flow

```
data.binance.vision ──(zip + CHECKSUM, verified, cached)──┐
data-api.binance.vision /api/v3/klines (recent closed) ───┤
                                                           ▼
           raw layer:   raw_klines.*  (exact source strings + source uri + sha256)
                        raw_funding_rates.*, raw_open_interest.*.5m, raw_<kind>_klines.*
                        (aggTrades / bookDepth: the verified cached zip files are the raw layer)
                                                           │ normalize + validate
                                                           ▼
     normalized layer:  candles.*.<tf>, funding_rates.*, open_interest.*.5m,
                        mark_price_klines.*, index_price_klines.*, premium_index_klines.*,
                        agg_trades.*.<date>, book_depth.*.<date>
                                                           │ quality monitor ──► data_quality_reports + DataQualityReport
                                                           ▼
        derived layer:  market_metrics.*.<tf>, agg_trade_bars.*.<tf>
                                                           ▼
       contracts:       MarketDataReference (every dataset version), MarketSnapshot,
                        DerivativesSnapshot, OrderBookSnapshot, FeatureDefinition
```

Every series dataset is a full-series immutable version: a new ingest reads the latest version,
merges new rows (first write wins; differing re-delivered values are counted as conflicts, never
overwritten) and writes a new version only if rows were added. Same content = same hash = no new
version (`DatasetStore` is idempotent).

### Candle semantics

* All timestamps are UTC (`Datetime(us, UTC)`). `open_time` is the bar start; `close_time` is
  **exclusive** (`open_time + interval`), i.e. Binance `close_time + 1 unit`.
* A candle is stored only if closed: `close_time <= now` (REST rows not yet closed are dropped,
  including from the raw layer).
* Boundary checks: `open_time` aligned to the interval; Binance close time must equal
  `open_time + interval - 1 unit` (ms or µs, detected per value). Anything else is rejected
  (`close_time_boundary`) and kept in the raw layer.
* Archive first, REST only for runs still missing after the archive (recent hours; archive
  publication lags about a day). Monthly files for completed months, daily files otherwise; a
  missing monthly file falls back to daily files, and days still missing after a monthly file
  are retried as daily files (real case: the USD-M monthly mark/index/premium kline files for
  2023-02, 2023-04 and 2026-06 lack whole days that the daily files contain).
* 4h candles are ingested natively and compared with 4h resampled from stored 1h candles
  (`resample_consistency` check; groups with missing 1h bars are not compared).

### Order book

`LocalOrderBook` implements the documented Binance procedures. Spot: buffer diffs, apply the REST
snapshot, refuse it if `lastUpdateId < first buffered U - 1`, drop `u <= lastUpdateId`, gap when
`U > local + 1`. USD-M: drop `u < lastUpdateId`, the first event must satisfy
`U <= lastUpdateId <= u`, afterwards `pu` must equal the previous `u`. A gap clears the book and
sets `needs_resync`; the next snapshot resynchronises (`sequence_status = resynced`). REST
snapshots are stored with their depth limit and sampling interval in `OrderBookSnapshot`.

### Derivatives

* Funding: monthly archive only (daily returns 404). `calc_time` has 0-23 ms jitter;
  `funding_time` is `calc_time` rounded to the hour; point-in-time availability is `calc_time`.
* Open interest: `metrics` daily archive, 5-minute observations (`observed_at` = `create_time`),
  rows out of order in the file (sorted, counted).
* Mark/index/premium klines from the archive (premium index may be negative).
* Basis: `(perp_close - spot_close) / spot_close * 1e4` on identical `close_time` (point in time).
* Liquidations: always `unavailable` (no public archive; futures streams geo-blocked).

## Contracts in / out

Out: `MarketDataReference` (every dataset version, raw/normalized/derived `layer`),
`DataQualityReport`, `MarketSnapshot`, `DerivativesSnapshot`, `OrderBookSnapshot`,
`FeatureDefinition`. In: none (sources are external).

Contract change: `market_data_reference` gained `dataset_kind` values `index_price`,
`agg_trade_bars`, `book_depth`, `market_metrics` and an optional nullable `layer` field
(backward compatible, `schema_version` stays 1.0.0); generated code refreshed with
`pnpm contracts:gen`.

## Database (migration `0100_market_intelligence.sql`)

* Seeds `data_sources`: `binance_vision_archive`, `binance_spot_rest`, `binance_usdm_rest`.
* `data_quality_reports`: one row per report (instrument, kind, timeframe, dataset id/version,
  job, status, window, counts, stale, max drift, full JSON payload). Also published to the
  contract store.
* `market_api_errors`: every failed HTTP attempt (time, source, job, method, url, status, error,
  retried).
* Uses foundation tables `ingestion_jobs`, `dataset_versions`, `feature_definitions`, contract store.

## Data quality monitor

| Check | Rule |
|---|---|
| `missing_intervals` | expected grid vs stored rows inside the window; warn on any gap, fail if > 5 % missing. Gaps listed as half-open ranges. |
| `duplicates` / `out_of_order` (stored) | fail (must never happen after normalization). |
| `batch_duplicates`, `batch_out_of_order`, `malformed_rows` | counts from the ingested batch with reasons and source row examples; malformed fail if > 1 %. |
| `ohlc_consistency` | low <= open/close <= high, positive prices (premium index exempt). |
| `outliers` | robust z of log returns vs trailing rolling median / IQR (past only, window 720); flagged, never removed; warn when > 1 % of rows. |
| `stale_feed` | last close older than 2 intervals (archive-only series: than the publication horizon). |
| `timestamp_drift` | max deviation of exchange close time from the boundary, plus REST clock drift vs server time; tolerance 1000 ms. |
| `api_errors` | failed HTTP attempts during the job (warn). |
| `source_conflicts` | differing values for an already stored timestamp (warn). |
| `resample_consistency` | native 4h vs 4h from 1h (warn on mismatch). |

Archive-only series (perp candles here, funding, OI) are assessed only up to their publication
horizon (daily archives: start of yesterday; monthly: start of the current month), so the expected
publication lag is not reported as missing data.

## Failure and recovery

* Network/5xx/429: retried with backoff; exhaustion becomes `ApiError`s, the file is reported as
  failed and the job ends `partial`; the next run fetches only what is still missing.
* Checksum mismatch: refetched once, then rejected (never cached) and the job is `partial`.
* Archive 404 (not yet published): reported, not an error; REST fills recent hours for spot.
* Process crash: nothing is committed (single transaction); dataset files without registry rows
  are harmless (content addressed, rewritten identically).
* Corrupted cache: detected by hash on read and refetched.
* Order book gaps: book invalidated and resynchronised from a new snapshot.

## Security and observability

No credentials; only public endpoints. TLS verification always on (proxy CA from environment).
Structured JSON logs (`candles_ingested`, HTTP requests, retries). Every run is an
`ingestion_jobs` row with params, status, rows, and a result JSON (fetch report, batch stats,
quality report id, drift, conflicts). API errors persisted in `market_api_errors`.

## Loader API (`quantlab.market.loader`)

```python
resolve_dataset(conn, store, kind, instrument_id, timeframe=None, *, version=None) -> StoredDataset
load_candles(conn, store, instrument_id, timeframe, start=None, end=None, *, version=None, as_of=None) -> pl.DataFrame
load_metrics(conn, store, instrument_id, timeframe, start=None, end=None, *, version=None, as_of=None) -> pl.DataFrame
compute_metrics(candles, timeframe) -> pl.DataFrame
load_funding(conn, store, instrument_id="binance:usdm_perp:BTCUSDT", start=None, end=None, *, version=None, as_of=None)
load_open_interest(conn, store, instrument_id="binance:usdm_perp:BTCUSDT", start=None, end=None, *, version=None, as_of=None)
load_derivative_klines(conn, store, kind, timeframe, start=None, end=None, *, instrument_id=PERP, version=None, as_of=None)
    # kind in {"mark_price", "index_price", "premium_index"}
load_agg_trade_bars(conn, store, instrument_id, timeframe, start=None, end=None, *, version=None, as_of=None)
load_basis(conn, store, timeframe, start=None, end=None, *, spot_instrument_id=SPOT, perp_instrument_id=PERP, as_of=None)
align_asof(bars, observations, *, bar_time="close_time", obs_time, tolerance=None, columns=None, prefix="")
list_datasets(conn, prefix="") -> pl.DataFrame
DatasetNotFoundError
```

`[start, end)` filters the primary time column; `as_of` keeps rows available at that time
(candles `close_time <= as_of`, funding `calc_time <= as_of`, OI `observed_at <= as_of`).
`version=` pins a dataset version. Missing bars are absent rows; `metrics.to_grid` materialises
them as nulls. Metrics for bar `t` use only bars with `close_time <= close_time_t`.

## Market metrics and feature definitions

Formulas (version 1, `B` = bars per year = 365*86400 / interval seconds). Missing bars are nulls on a
regular grid: rolling windows containing a missing bar are null, recursive averages restart after a
gap (seeded with the simple mean of the first n bars).

| Feature | Formula | Unit | Lookback bars |
|---|---|---|---|
| `return_1@1` | c_t / c_{t-1} - 1 | ratio | 2 |
| `log_return_1@1` | r_t = ln(c_t / c_{t-1}) | log_ratio | 2 |
| `hl_range_pct@1` | (h_t - l_t) / c_t | ratio | 1 |
| `true_range@1` | max(h_t - l_t, \|h_t - c_{t-1}\|, \|l_t - c_{t-1}\|) | quote_price | 2 |
| `atr_14@1` | ATR_t = ATR_(t-1) + (TR_t - ATR_(t-1)) / 14; seed = mean(TR, first 14 bars of segment) | quote_price | 15 |
| `atr_pct_14@1` | atr_14_t / c_t | ratio | 15 |
| `taker_buy_ratio@1` | taker_buy_base_t / v_t | ratio | 1 |
| `realized_vol_{24,72,168,720}@1` | sqrt(B) * std_{ddof=1}(r over last n bars) | annualized_ratio | n+1 |
| `sma_{20,50,200}@1`, `dist_sma_n@1` | mean(c over last n); c_t / sma_n_t - 1 | quote_price / ratio | n |
| `ema_{20,50}@1` | EMA_t = EMA_(t-1) + 2/(n+1) (c_t - EMA_(t-1)) | quote_price | n |
| `sma_slope_50@1` | sma_50_t / sma_50_(t-10) - 1 | ratio | 60 |
| `ema_slope_20@1` | ema_20_t / ema_20_(t-5) - 1 | ratio | 25 |
| `roc_{24,168}@1` | c_t / c_(t-n) - 1 | ratio | n+1 |
| `relative_volume_{24,168}@1` | v_t / mean(v_(t-n) .. v_(t-1)) | ratio | n+1 |
| `volume_zscore_168@1` | (v_t - mean(prev 168)) / std(prev 168) | zscore | 169 |
| `realized_vol_24_pctile_720@1` | (1/720) * #{k in 1..720: rv24_(t-k) <= rv24_t} | fraction | 745 |
| `vol_compression_flag@1` / `vol_expansion_flag@1` | pctile <= 0.2 / pctile >= 0.8 | flag | 745 |
| `mid_price@1`, `spread_bps@1` | (bid+ask)/2; (ask-bid)/mid * 1e4 | quote_price / bps | 0 |
| `depth_imbalance_{10,50}bps@1`, `depth_notional_{10,50}bps@1` | (bid_n - ask_n)/(bid_n + ask_n) of notional within n bps of mid; bid_n + ask_n | ratio / quote | 0 |
| `book_depth_imbalance_1pct@1` | (notional(-1%) - notional(+1%)) / sum (bookDepth archive) | ratio | 0 |
| `trade_flow_imbalance@1` | (buy_volume - sell_volume) / (buy + sell) | ratio | 1 |
| `basis_bps@1` | (perp_close_t - spot_close_t) / spot_close_t * 1e4 | bps | 1 |

The catalogue is registered by `quantlab market register-features` (idempotent; changing the
formula of an existing `name@version` raises `FeatureVersionConflictError`, so a change requires a
new version).

## CLI usage

```bash
cd python
uv run quantlab db migrate
uv run quantlab market ingest-candles --market spot --interval 1h --start 2023-01-01
uv run quantlab market ingest-candles --market usdm_perp --interval 4h --start 2023-01-01 --no-rest
uv run quantlab market backfill --market spot --interval 1h
uv run quantlab market ingest-derivatives --start 2023-01-01 --kinds funding,open_interest,mark_price,index_price,premium_index
uv run quantlab market ingest-agg-trades --market spot --start 2026-12-09 --end 2026-12-10 --interval 1h
uv run quantlab market ingest-book-depth --start 2026-12-09 --end 2026-12-10
uv run quantlab market book-snapshot --market spot --limit 100
uv run quantlab market quality-report --market spot --interval 1h --kind candles
uv run quantlab market register-features
uv run quantlab market snapshot --market spot --interval 1h --with-book
uv run quantlab market derivatives-snapshot --interval 1h
uv run quantlab market datasets
```

Data directory: `QUANTLAB_DATA_DIR` (default `<repo>/data`); raw archive cache under
`data/raw_archives/`.

## Test plan

Unit tests (`python/tests/market/`, recorded real fixtures plus in-test synthetic data clearly named
`SYNTHETIC`): adapters (`test_adapters.py`), candle normalization (`test_candles.py`), order book
(`test_orderbook.py`), trades and derivatives (`test_trades_derivatives.py`), metrics including
Hypothesis no-look-ahead properties (`test_metrics.py`), quality monitor (`test_quality.py`).
Integration tests (`test_integration.py`, `@pytest.mark.integration`, isolated temp DB, mock
transports serving recorded archives): idempotency, backfill, unfillable gaps, checksum failures,
REST, 4h verification, derivatives, snapshots, features, loader, CLI registration. One network
test (`test_network_real_archive_and_spot_rest`, `QUANTLAB_NETWORK_TESTS=1`). Fixture provenance:
`python/tests/market/fixtures/README.md`.

## Real data ingested (dev DB `quantlab`, data dir `data/`, 2026-12-11 ~10:30-10:36 UTC)

Commands: the CLI examples above with `--start 2023-01-01` for spot and perp 1h/4h candles and
`ingest-derivatives` for all five kinds; then `register-features` (38 definitions), `snapshot` for
spot (with REST book) and perp 1h, `derivatives-snapshot`. A complete second run added 0 rows to
every candle, funding and OI dataset (no new versions).

| Dataset id (latest version) | Rows | Range (open/observation time) | Quality |
|---|---|---|---|
| `candles.binance.spot.BTCUSDT.1h@1` | 34,568 | 2023-01-01 00:00 .. 2026-12-11 09:00 | warn: real exchange gap 2023-03-24 12:00-14:00 (trading halt; the archive's 12:00 candle is a zero-volume partial candle closing 12:39:41.646 and is rejected as `close_time_boundary`, 13:00 absent from archive and REST) |
| `candles.binance.spot.BTCUSDT.4h@1` | 8,642 | 2023-01-01 .. 2026-12-11 04:00 | pass |
| `candles.binance.usdm_perp.BTCUSDT.1h@1` | 34,560 | 2023-01-01 .. 2026-12-10 23:00 | pass (assessed to the archive publication horizon) |
| `candles.binance.usdm_perp.BTCUSDT.4h@1` | 8,640 | 2023-01-01 .. 2026-12-10 20:00 | warn: native 4h differs from 1h resample at 2023-11-10 12:00 and 2024-10-28 20:00 (exchange data) |
| `funding_rates.binance.usdm_perp.BTCUSDT@1` | 4,290 | 2023-01-01 00:00 .. 2026-11-30 16:00 | pass (December not yet published) |
| `open_interest.binance.usdm_perp.BTCUSDT.5m@1` | 414,587 | 2023-01-01 00:00 .. 2026-12-10 23:55 | warn: 133 of 414,720 intervals missing in 4 gaps present in the archive (largest 2024-02-16 13:35-24:00); outliers flagged |
| `mark_price_klines.binance.usdm_perp.BTCUSDT.1h@2` | 34,560 | 2023-01-01 .. 2026-12-10 23:00 | pass (v1 had 34,512; v2 filled 2 days from daily files) |
| `index_price_klines.binance.usdm_perp.BTCUSDT.1h@2` | 34,560 | same | pass (v1 34,440; 5 days filled from daily files) |
| `premium_index_klines.binance.usdm_perp.BTCUSDT.1h@2` | 34,560 | same | pass |
| `market_metrics.binance.spot.BTCUSDT.1h@1` / `...usdm_perp...1h@1` | 34,568 / 34,560 | as candles | derived |

Raw-layer datasets: `raw_klines.*` (spot 1h 34,570 rows incl. the rejected rows, spot 4h 8,642,
perp 1h 34,560, perp 4h 8,640), `raw_funding_rates.*` (4,290), `raw_open_interest.*.5m` (414,587),
`raw_{mark_price,index_price,premium_index}_klines.*.1h` (34,560 each). Raw point-series datasets
hold unparsed strings, so their registered time range is the retrieval window. Verified archive
cache: `data/raw_archives/data.binance.vision/` (57 monthly/daily kline files per series,
47 monthly funding files, 1,440 daily metrics files).

## Acceptance criteria (master plan §6)

| Criterion | Evidence |
|---|---|
| Historical candle ingestion is repeatable and idempotent | `test_integration.py::test_candle_ingestion_is_idempotent_and_layers_are_separate` (re-run and forced re-run create no new version, no refetch), `test_funding_ingestion_monthly_archive`, `test_derivatives_ingestion_and_snapshot`, `test_agg_trades_day_partition_and_bars`, `test_candles.py::test_merge_series_first_write_wins_and_reports_conflicts`; real run: second run of each command adds 0 rows. |
| Missing candle intervals are detected and backfilled | `test_integration.py::test_gap_detection_and_backfill`, `test_unfillable_gap_is_reported_never_filled`, `test_recent_candles_from_spot_rest_closed_only`, `test_candles.py::test_find_gaps_half_open_ranges`, `test_quality.py::test_missing_intervals_reported_with_gaps_and_threshold`. |
| UTC timestamps and candle-close semantics are tested | `test_candles.py::test_ms_and_us_files_normalise_identically_to_utc_exclusive_close`, `test_epoch_unit_detection`, `test_closed_candle_semantics_drop_unclosed_rest_candle`, `test_real_1h_resampled_matches_native_4h`, `test_integration.py::test_loader_windows_versions_and_errors` (as_of on close time), `test_4h_ingested_natively_and_verified_against_1h`. |
| WebSocket disconnects trigger recovery and resynchronization | Sequence/resync logic: `test_orderbook.py::test_real_stream_gap_triggers_resync_and_recovers`, `test_real_spot_stream_synchronises_and_stays_in_sync`, `test_spot_snapshot_older_than_first_event_is_refused`, `test_futures_pu_chain_and_first_event_rule`, `test_futures_first_event_must_straddle_snapshot`. Connection-level reconnects belong to the live collector (see `engine01_live_collector.md`). |
| Raw data is retained separately from derived features | `test_integration.py::test_candle_ingestion_is_idempotent_and_layers_are_separate` (raw strings vs typed normalized datasets, parent refs, `layer`), `test_market_snapshot_and_metrics_dataset` (derived layer), `test_candles.py::test_malformed_rows_are_rejected_and_kept_in_raw`, `test_adapters.py::test_fetch_verifies_checksum_and_caches`. |
| Every derived metric has a documented formula and version | Table above; `test_metrics.py::test_every_metric_has_a_registered_definition`, `test_candle_feature_lookbacks_documented`, `test_integration.py::test_feature_registration_idempotent_and_version_guard`. |
| Tests cover normal, duplicate, missing, delayed, and malformed data | normal: `test_quality.py::test_clean_series_passes`; duplicate: `test_candles.py::test_duplicates_and_out_of_order_are_counted_and_resolved`, `test_trades_derivatives.py::test_agg_trades_malformed_duplicates_and_id_gaps`; missing: `test_gap_detection_and_backfill`, `test_metrics.py::test_missing_bars_null_windows_never_filled`; delayed/out-of-order: `test_trades_derivatives.py::test_metrics_open_interest_out_of_order_file`, `test_quality.py::test_stale_feed_and_drift_and_batch_and_api_errors`, `test_recent_candles_from_spot_rest_closed_only`; malformed: `test_candles.py::test_malformed_rows_are_rejected_and_kept_in_raw`, `test_orderbook.py::test_from_ws_handles_combined_stream_and_rejects_malformed`; checksum: `test_adapters.py::test_checksum_mismatch_is_rejected_not_cached`, `test_integration.py::test_checksum_mismatch_marks_job_partial`. |
| No look-ahead in metrics | `test_metrics.py::test_no_look_ahead_changing_future_bars_never_changes_past`, `test_no_look_ahead_with_gaps`, `test_trailing_percentile_uses_past_only`, `test_trades_derivatives.py::test_basis_is_point_in_time_aligned`, funding point-in-time in `test_funding_ingestion_monthly_archive`. |

## Known limitations

* USD-M REST (`fapi.binance.com`) and futures WebSocket return HTTP 451 here: perp candles, mark,
  index and premium klines and OI end at the latest archived day (about one day lag). The adapter
  is implemented and tested against mock responses following the documented shapes only. Set
  `QUANTLAB_BINANCE_FAPI_BASE_URL` where reachable.
* Funding is published monthly only: the current month's funding is unavailable until the next
  month's archive appears (`DerivativesSnapshot.funding_rate.status` is `delayed`/`unavailable`).
* Liquidations are always `unavailable`.
* aggTrades and bookDepth are ingested per day on demand (large files); no bulk history was loaded.
* Outlier detection on open interest flags real jumps; it only warns.
* `taker_buy_*` and `trade_count` are as reported by Binance; not reconciled against aggTrades.

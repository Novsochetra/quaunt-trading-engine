# Engine 01 - Live collector (`ts/market-collector` + `quantlab.market.live`)

Live part of the Market Intelligence Engine (master plan §6: Exchange Adapter - WebSocket live
streams and connection health; Order Book Collector; Trade Collector; Data Quality Monitor - stale
feeds, timestamp drift). Per ADR 0002 the WebSocket collector is TypeScript; Python compacts its raw
output into immutable Parquet datasets. Network constraints per ADR 0005.

## Responsibility and boundaries

| Component | Does | Does not |
|---|---|---|
| `ts/market-collector` (`@quantlab/market-collector`) | Connect to Binance public combined streams, keep the connection alive (backoff, liveness, 24h rotation), write every frame **as received** with receive timestamps to append-only hourly JSONL, maintain a sequence-validated local order book and emit sampled `OrderBookSnapshot` JSONL, publish health (file + optional HTTP). | No trading decisions, no API keys, no database access, no derived metrics. |
| `quantlab.market.live` (Python) | Read *completed* hourly partitions, validate, de-duplicate, write raw-layer Parquet via `DatasetStore`, publish a `DataQualityReport` per dataset (gaps, reconnect windows, duplicates, malformed, drift, staleness). | Never fills missing observations; never rewrites raw JSONL. |

Historical ingestion, metrics and the rest of `quantlab.market` belong to the main Engine 01 package
(other doc); this package imports only `quantlab.common.*` and `quantlab.contracts`.

## Module design

TypeScript (`ts/market-collector/src`):

| Module | Purpose |
|---|---|
| `binance.ts` | Market profiles (spot `wss://data-stream.binance.vision` + `https://data-api.binance.vision`; USD-M `wss://fstream.binance.com` + `https://fapi.binance.com`, both overridable), stream names, payload parsing/validation (`depthUpdate`, REST snapshot, kline `k.x`). |
| `connection.ts` | `StreamConnection`: WebSocket lifecycle. Exponential backoff with equal jitter (`[cap/2, cap]`, cap = min(60 s, 1 s·2^n), reset after 60 s stable), connect timeout (10 s), idle timeout (30 s without any frame), application ping (`LIST_SUBSCRIPTIONS` every 30 s, pong within 10 s; protocol pings from Binance are answered by Node's WebSocket automatically), **make-before-break rotation** after 23h50m (Binance drops connections at 24 h): a second connection is opened and the old one closed once the new one delivers data. Injectable socket factory/clock/random. |
| `orderbook.ts` | L2 book with exact decimal-string ordering (no float rounding), zero-qty removal, bounded size. |
| `booksync.ts` | `BookSynchronizer`: Binance local-book procedure. Spot: buffer diffs, fetch REST snapshot, refetch if `lastUpdateId < U-1` of the first relevant buffered event, drop `u <= lastUpdateId`, live: skip `u <= local`, gap if `U > local+1`. Futures: first event `U <= lastUpdateId <= u` (or `pu == lastUpdateId`), then `pu == previous u`. Gap/disconnect -> book cleared, rebuffer, resync with retry backoff. `sample()` returns `in_sync`, `resynced` (first sample after a resync) or `gap_detected` (marker with **no levels**, the invalid book is never published). |
| `writer.ts` | `PartitionedJsonlWriter`: `<root>/<stream>/<YYYY-MM-DD>/<HH>/part-<session>-<seq>.jsonl.inprogress`, fsync + atomic rename to `.jsonl` at the hour boundary (also for idle partitions) and on shutdown; files opened with `wx`, completed files never reopened/overwritten; lock file (one collector per directory); orphaned in-progress files of a crashed session are finalised on the next start. |
| `monitor.ts` | `FeedMonitor`: per-stream counts, last receive/event time, lag, stale flag + episodes (thresholds: depth 5 s, aggTrade 60 s, kline 15 s), drift `receive - E` (last/min/max/mean). |
| `exchange.ts` | REST: depth snapshot, server time -> clock offset/RTT, symbol status (`exchangeInfo`), every 10 min. |
| `collector.ts` | Wires everything; validates every outgoing `OrderBookSnapshot` with `ContractValidator` from `@quantlab/contracts` (invalid payloads are dropped and counted); heartbeat file every 5 s; optional `GET /health` (127.0.0.1 by default; 200 when `ok`, 503 when `degraded`/`down`). |
| `main.ts`, `config.ts` | CLI/env config, `--duration`, SIGINT/SIGTERM graceful shutdown, SIGUSR2 = operator-forced reconnect. |

Python (`python/src/quantlab/market/live`): `rawfiles.py` (partition discovery, envelope parsing,
torn-line detection), `compaction.py` (validators, de-dup, sequence/gap analysis, dataset writes,
reports), `cli.py` (`register(subparsers)` -> `live-compact`).

## Data flow and formats

```
Binance WS (combined stream) --frames--> collector --raw JSONL--> data/live/raw/<stream>/<date>/<HH>/*.jsonl
           REST depth snapshot ---------^      \--OrderBookSnapshot JSONL--> data/live/book_snapshots/<SYMBOL>/<date>/<HH>/
                                                \--heartbeat--> data/live/health.json  (+ GET /health)
quantlab market live-compact --> DatasetStore raw layer (Parquet) + DataQualityReport (contract_records)
```

Raw line (exactly these keys): `{"receive_time": "...Z", "exchange_event_time": "...Z"|null,
"stream": "<name>", "payload": <data>}`. The payload is the `data` member of the combined-stream
frame **byte-for-byte** (sliced from the received text; JSON re-serialisation only as a fallback).
Klines are written for every update; closedness is the payload's `k.x`. Special partitions:
`_collector` (session start/stop, `ws_*` connection events, `book_*` sync events, `stale_start/end`,
`exchange_status`), `_malformed` (unparseable frames, payload = raw text), `_rest_depth` (every REST
snapshot used for a (re)sync). Partitioning is by UTC **receive** time.

Datasets (layer `raw`, `source_id` `binance_spot_ws`/`binance_usdm_ws` from migration 0150):

| dataset_id | kind | content / de-dup key |
|---|---|---|
| `live.agg_trades.binance.<market>.<SYM>.<date>` | `live_agg_trades` | agg trade id; prices/qty as exact decimal strings; `is_buyer_maker` (aggressor side) |
| `live.candles.binance.<market>.<SYM>.<interval>.<date>` | `live_candles` | closed klines only, open_time; `close_time = T + 1 ms` (exclusive convention) |
| `live.order_book_snapshots.binance.<market>.<SYM>.<date>` | `live_order_book_snapshots` | snapshot_id and (last_update_id, status); `gap_detected` markers kept |

## Contracts

* Out (TS): `OrderBookSnapshot` 1.0.0 (validated before writing; `depth_limit`, `sampling_interval_ms`,
  `sequence_status`, provenance with WS URL + REST snapshot URL/retrieval time).
* In (Python): `OrderBookSnapshot` (re-validated via `validate_payload`).
* Out (Python): `DataQualityReport` 1.0.0, `dataset_kind` `live_*`, `report_id`
  `dq.live.<kind>.binance.<market>.<SYM>[.<tf>].<date>.<hash16>` (hash = dataset content hash).
  No contract changes were needed.

## DB tables

None created. Migration `0150_live_collector_sources.sql` only seeds `data_sources` rows
(`binance_spot_ws`, `binance_usdm_ws`, `ON CONFLICT DO NOTHING`). Datasets go to `dataset_versions`
(foundation), reports to `contract_records` (foundation). `instrument_id`/`source_id` are set only if
the referenced rows exist.

## Failure handling and recovery

| Failure | Detection | Recovery / evidence |
|---|---|---|
| Socket closed / network error | `onclose` | backoff + jitter reconnect; `ws_disconnected`/`ws_connected` events; book invalidated -> `gap_detected` markers -> resync -> `resynced` |
| Half-open / silent connection | idle timeout, pong timeout, connect timeout | connection dropped and reconnected |
| 24h server disconnect | rotation timer (23h50m) | make-before-break, no gap; duplicates during overlap de-duplicated downstream |
| Missed depth update | `U > local+1` (spot) / `pu != local` (futures) | `book_gap` event, book cleared, resync from a fresh REST snapshot |
| Snapshot older than stream / REST error / 429 | sequence check, HTTP status | refetch with backoff (`snapshot_stale`, `snapshot_error` events) |
| Stale stream | feed monitor thresholds | `stale_start/end` events, health `degraded` |
| Malformed frame / payload | JSON / shape validation | kept in `_malformed`; counted; compaction reports `malformed_count` (fail) |
| Crash mid-file | `.inprogress` left behind | finalised on next start; torn last line counted as malformed |
| Collector not running | session stop -> start | `collector_downtime` gap windows in reports |

## Security and observability

Only public endpoints; no credentials read or stored. Health server binds 127.0.0.1 unless
`--health-host` is given. Structured JSON logs on stderr; heartbeat JSON includes per-stream
messages, lag, stale flag, drift stats, connection state/reconnects/rotations/ping RTT, book
state/resyncs/gaps/last update id, writer stats and exchange status (server-time clock offset,
`symbol_status`). Partition names are validated (no path traversal).

## Usage

```bash
# Live spot collection (default streams kline_1h,kline_4h,aggTrade,depth), bounded run of 3 minutes:
pnpm --filter @quantlab/market-collector start --duration 180 --health-port 8787
#   options: --market spot|usdm_perp --symbol BTCUSDT --streams ... --out-dir --book-dir --health-file
#            --sample-ms 1000 --depth-limit 20 --snapshot-limit 1000 --ws-url --rest-url
#   env:     QUANTLAB_COLLECTOR_<OPTION> (e.g. QUANTLAB_COLLECTOR_SYMBOL), QUANTLAB_DATA_DIR
curl -s localhost:8787/health | jq .status
kill -USR2 $(pgrep -f '^node .*dist/main.js')   # force a reconnect (recovery drill); signal the node
                                                 # process, not the pnpm wrapper (USR2 terminates a shell)

# Compaction of completed hours (wired by the integrator as `quantlab market live-compact`):
cd python && uv run python -m quantlab.market.live.cli live-compact --raw-dir ../data/live/raw --date 2026-12-11
#   --include-open-hours: also take finalized files of the current hour (after a bounded run)
```

The `start` script builds `@quantlab/contracts` and the collector, then runs
`NODE_USE_ENV_PROXY=1 node dist/main.js` (honours `HTTPS_PROXY` where egress goes through a proxy;
harmless otherwise).

## Test plan

TypeScript (vitest, `ts/market-collector/test`, 35 tests) using **real recorded frames** from
`data-stream.binance.vision` plus a real REST depth snapshot (`test/fixtures/README.md` has the
provenance), a fake WebSocket and fake timers/clock. Futures sequencing uses **synthetic** events
(the futures endpoints return HTTP 451 here). Python (pytest, `python/tests/market/live`, 22 tests,
3 integration tests against an isolated PostgreSQL DB) uses the same real payloads wrapped in
collector envelopes, with synthetic duplicates/malformed lines/collector events generated in tests.

## Known limitations

* USD-M futures adapter is implemented (`pu` rule, URLs/paths configurable) but unverified against
  the live service (HTTP 451 from this environment); Binance has announced changes to futures WS
  URL routing - override `--ws-url` if needed.
* The standard WebSocket API cannot send protocol pings; liveness uses `LIST_SUBSCRIPTIONS` as an
  application-level ping plus idle timeout.
* Drift `receive - E` mixes network latency and clock offset; the REST clock offset in health
  (`exchange.clock_offset_ms`, midpoint method) is RTT-bounded only.
* Raw depth diffs are retained as JSONL (not compacted to Parquet); they are used for sequence-gap
  analysis. A full day of `depth@100ms` is ~2-3 GB of JSONL; compaction parses it fully (minutes).
* Data are partitioned by receive date; an event received after midnight lands in the next date.
* One collector per output directory (lock file). `gap_detected` snapshots carry no levels.

## Acceptance criteria (Engine 01, live part)

| Criterion | Evidence |
|---|---|
| WebSocket disconnects trigger recovery and resynchronization | TS `collector.test.ts` "writes raw JSONL exactly as received, syncs the book, survives a disconnect and resyncs" (disconnect -> backoff reconnect -> `gap_detected` -> REST resync -> `resynced`); `connection.test.ts` (backoff growth/jitter/reset, idle/pong/connect timeouts, make-before-break rotation, clean stop); `booksync.test.ts` "detects a missing (dropped) update, marks the gap and resyncs", "invalidates on disconnect...", "refetches when the snapshot is older...", "retries snapshot failures...", futures "resyncs on a pu break"; live run below (SIGUSR2-forced reconnect). |
| Raw data retained separately from derived features | Raw JSONL (exact payload bytes + receive time) under `data/live/raw`, never rewritten (`writer.test.ts`); Parquet written with `layer='raw'`; book snapshots in a separate tree. |
| Tests cover normal data | Real-fixture sync `booksync.test.ts` "buffers, fetches the snapshot..."; `binance.test.ts`; Python `test_rawfiles.py::test_parse_real_envelope`, `test_validation.py::test_real_*`. |
| ... duplicate data | `booksync.test.ts` "ignores duplicate (replayed) events"; Python `test_compaction.py::test_compact_day_dedup_gaps_and_idempotency` (duplicate trades/klines/snapshots), `test_reconnect_replay_is_deduplicated`, `test_validation.py::test_depth_sequence_gaps_on_real_events`. |
| ... missing data | dropped depth update -> gap (`booksync.test.ts`), dropped trade id -> `missing_count` + gap window, missing candle closes (`test_compact_day_dedup_gaps_and_idempotency`), collector downtime windows (`test_collector_windows_synthetic_events`). |
| ... delayed data | stale detection with fake clock (`monitor.test.ts`), stale streams in recorded replay (`collector.test.ts`), drift stats (`monitor.test.ts`, report `max_timestamp_drift_ms`), snapshot older than stream (`booksync.test.ts`). |
| ... malformed data | `binance.test.ts` "rejects malformed depth payloads", unparseable frame -> `_malformed` (`collector.test.ts`), `test_rawfiles.py::test_malformed_envelopes_rejected` + torn lines, `test_validation.py::test_malformed_agg_trades`, contract-invalid snapshot in `test_compact_day_dedup_gaps_and_idempotency`. |
| Idempotent ingestion | `test_compact_day_dedup_gaps_and_idempotency` (re-run -> same dataset versions, report not re-published). |
| UTC / candle-close semantics | `test_real_klines_closed_only_and_boundaries` (exclusive `close_time`, boundary check), `writer.test.ts` UTC hour partitions. |
| Contract validation of outputs | every snapshot validated by `ContractValidator` in the collector and re-validated in `collector.test.ts`; reports via `from_payload`. |

## Live run evidence (2026-12-11, real `data-stream.binance.vision` + `data-api.binance.vision`)

Command: `pnpm --filter @quantlab/market-collector start --duration 180 --health-port 18787`
(defaults: BTCUSDT spot, `kline_1h,kline_4h,aggTrade,depth`, sample 1000 ms, depth 20, REST
snapshot 1000), session `20261211T102304Z-3271f0`, 10:23:04.439Z-10:26:04.441Z. At 10:24:25.557Z a
reconnect was forced with `SIGUSR2`.

* Raw lines: aggTrade 2550, depth@100ms 1777, kline_1h 89, kline_4h 89 (no candle closed in the
  window, so 0 closed klines - correct), `_collector` 12, `_rest_depth` 2, `_malformed` 0.
* Connection: 2 connects, 1 disconnect (`4000 SIGUSR2`), backoff 735 ms, reconnected at
  10:24:26.920Z (1.36 s window); app-ping RTT 209-247 ms; health `/health` returned `ok`.
* Order book: initial sync 1 s after start (snapshot `lastUpdateId` 105144030500), 1 invalidation,
  **1 resync** at 10:24:27.860Z (snapshot 105144091002), 0 sequence gaps while connected, 1759 diff
  events applied; 178 `OrderBookSnapshot` lines (175 `in_sync`, 2 `gap_detected`, 1 `resynced`), all
  validated by `ContractValidator` (0 invalid).
* Drift (receive - E): mean ~77-79 ms, max 138 ms; REST clock offset +524 ms (RTT 1296 ms through
  the egress proxy); symbol status `TRADING`.
* Compaction (`live-compact --include-open-hours`, isolated DB `quantlab_live_demo` migrated with
  0001 + 0150): `live.agg_trades...2026-12-11` v1, 2550 rows, **4 missing agg trade ids
  (4163477803..4163477806) during the forced disconnect** -> report `warn` with gap
  10:24:24.828Z-10:24:27.173Z; `live.order_book_snapshots...` v1, 178 rows, depth sequence gap
  `after u=105144090350 got U=105144090723` + book-resync window reported; candle reports with 0 rows
  and the reconnect window. Second run: same dataset versions, reports not re-published (idempotent).
  Without `--include-open-hours` nothing was compacted (hour 10 not yet over), as designed.

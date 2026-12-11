# Engine 01 recorded fixtures (real Binance data)

Every file here was downloaded or recorded from the real public Binance source. Nothing was hand-written or
edited; truncated files keep the original bytes of the first N lines. Total payload is about 120 KB.
Retrieval time: 2026-12-11, roughly 10:21:25 to 10:21:40 UTC (WebSocket recording started 10:21:25Z).

## `archive/`: Binance public data archive

Base URL: `https://data.binance.vision/`. The directory layout mirrors the archive paths exactly, e.g.
`archive/spot/daily/klines/BTCUSDT/1h/BTCUSDT-1h-2026-12-09.zip` is
`https://data.binance.vision/data/spot/daily/klines/BTCUSDT/1h/BTCUSDT-1h-2026-12-09.zip`.
Each `.zip` is next to the `.zip.CHECKSUM` file published alongside it (SHA-256), unmodified.

| File | Notes |
| --- | --- |
| `spot/daily/klines/BTCUSDT/1h/BTCUSDT-1h-2023-01-01.zip` | millisecond timestamps (pre-2025), no header |
| `spot/daily/klines/BTCUSDT/{1h,4h}/BTCUSDT-*-2026-12-09.zip` | microsecond timestamps (2025+), no header |
| `futures/um/daily/klines/BTCUSDT/{1h,4h}/BTCUSDT-*-2026-12-09.zip` | USD-M perp, ms, with header |
| `futures/um/daily/markPriceKlines/BTCUSDT/1h/BTCUSDT-1h-2026-12-09.zip` | mark price klines |
| `futures/um/daily/premiumIndexKlines/BTCUSDT/1h/BTCUSDT-1h-2026-12-09.zip` | premium index (negative values) |
| `futures/um/daily/metrics/BTCUSDT/BTCUSDT-metrics-2026-12-09.zip` | 5-min open interest / ratios, 288 rows, out of order |
| `futures/um/monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-2023-01.zip` | 93 funding events (monthly only) |

Truncated CSVs (first lines of the extracted CSV; original zip too large for a fixture):

* `spot_aggTrades_BTCUSDT-2026-12-09_first150.csv`: first 150 lines of
  `data/spot/daily/aggTrades/BTCUSDT/BTCUSDT-aggTrades-2026-12-09.zip` (no header, µs timestamps).
* `futures_um_aggTrades_BTCUSDT-2026-12-09_first150.csv`: header + first 150 rows of
  `data/futures/um/daily/aggTrades/BTCUSDT/BTCUSDT-aggTrades-2026-12-09.zip`.
* `futures_um_bookDepth_BTCUSDT-2026-12-09_first120.csv`: header + first 120 rows of
  `data/futures/um/daily/bookDepth/BTCUSDT/BTCUSDT-bookDepth-2026-12-09.zip`.

Tests that need a zip of these build one in memory and compute the checksum inside the test.

## `rest/`: Binance spot market-data REST

Base URL: `https://data-api.binance.vision` (public market data only, no keys).

* `spot_klines_1h_limit5.json`: `GET /api/v3/klines?symbol=BTCUSDT&interval=1h&limit=5`. The last
  candle (open 10:00Z) was still open at recording time; tests check it is dropped.
* `spot_depth_limit20.json`: `GET /api/v3/depth?symbol=BTCUSDT&limit=20`.
* `spot_time.json`: `GET /api/v3/time`.
* `spot_exchange_info_BTCUSDT.json`: `GET /api/v3/exchangeInfo?symbol=BTCUSDT`.

USD-M futures REST (`fapi.binance.com`) returns HTTP 451 from this environment, so there are no
recorded futures REST fixtures; the futures adapter is tested against mock responses that follow the
documented response shapes.

## `ws/`: spot diff-depth stream

* `spot_depth_diff_events.jsonl`: 40 consecutive events from
  `wss://data-stream.binance.vision/ws/btcusdt@depth@100ms`; each line is
  `{"recv_ms": <local receive epoch ms>, "msg": <raw event>}`.
* `spot_depth_snapshot_for_events.json`: `GET https://data-api.binance.vision/api/v3/depth?symbol=BTCUSDT&limit=50`
  requested after the 5th event was received, stored as
  `{"recv_ms", "request_ms", "payload"}` (payload `lastUpdateId` 105143936118). Used to replay the
  documented snapshot + buffered-events synchronization.

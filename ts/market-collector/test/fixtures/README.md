# Recorded Binance spot fixtures (real data)

Captured from the public Binance spot market-data endpoints by
`ts/market-collector/scripts/capture-fixtures.mjs` on 2026-12-11 (UTC); exact times are in
`capture_meta.json`. Nothing in these files was edited.

| File | Source | Content |
|---|---|---|
| `spot_stream_messages.jsonl` | `wss://data-stream.binance.vision/stream?streams=btcusdt@kline_1m/btcusdt@kline_1h/btcusdt@kline_4h/btcusdt@aggTrade/btcusdt@depth@100ms` | 49 raw WebSocket text frames (combined-stream envelope `{"stream","data"}`), one per line, in receive order: 28 contiguous `depthUpdate` events (`U` = previous `u` + 1), 12 consecutive `aggTrade` events, kline updates for 1m/1h/4h including one **closed** 1m kline (`k.x = true`). |
| `spot_depth_snapshot_limit100.json` | `https://data-api.binance.vision/api/v3/depth?symbol=BTCUSDT&limit=100` | Raw REST body (`lastUpdateId = 105142811971`), requested after the 8th buffered depth event, so its `lastUpdateId` falls inside the buffered `[U, u]` ranges - exactly the situation of the Binance "manage a local order book" procedure. |
| `capture_meta.json` | - | URLs and capture timestamps. |

No USD-M futures fixtures exist: `fstream.binance.com` / `fapi.binance.com` return HTTP 451 from
this environment (ADR 0005). Futures sequencing (`pu`) tests therefore use **synthetic** events
generated inside the tests and named `synthetic*`.

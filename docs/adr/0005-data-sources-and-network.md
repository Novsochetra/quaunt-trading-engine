# ADR 0005 - Market data sources and network constraints

* Status: accepted (2026-12-11)

## Context
From the development environment, `api.binance.com` and `fapi.binance.com` return HTTP 451
(geo-restricted) and the futures WebSocket is unreachable. Reachable: `data.binance.vision`
(official public bulk archives for spot and USD-M futures: klines, aggTrades, trades, fundingRate,
metrics incl. open interest, bookDepth, mark/index/premium klines), `data-api.binance.vision`
(public spot market-data REST) and `wss://data-stream.binance.vision` (public spot streams).

## Decision
* Historical data: Binance public bulk archives (with their published `.CHECKSUM` files) as the
  primary source, plus `data-api.binance.vision` REST for recent spot candles.
* Live: spot WebSocket via `data-stream.binance.vision`. USD-M live streams/REST are implemented
  behind the same adapter interface with configurable base URLs, but cannot be exercised from
  this environment; tests use recorded fixtures.
* CCXT is not used initially: the required endpoints are few and well-documented, and direct
  adapters give us exact control over timestamps and sequence numbers. Revisit when adding venues.

## Consequences
Futures data in this environment is daily-batch (archive publication lag ~1 day). Liquidation
data is not available from public archives and is marked `unavailable`, never estimated silently.

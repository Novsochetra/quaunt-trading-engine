# ADR 0002 - Python owns quantitative and decision logic; TypeScript owns API, UI and live streaming

* Status: accepted (2026-12-11)

## Context
The plan suggests Node.js/TypeScript for API, orchestration and exchange adapters, and Python for
quantitative work. Implementing cost models, risk rules or fill simulation twice (once per
language) would create two sources of truth for safety-critical, deterministic logic.

## Decision
* **Python (`quantlab`)**: historical ingestion (REST/bulk archives -> Parquet), data quality,
  metrics, research, regimes, strategies, backtesting, validation, deterministic risk, paper
  execution, the AI layer, batch job entry points (`quantlab` CLI).
* **TypeScript (`ts/`)**: contract types + validators, live WebSocket market collector (exchange
  stream adapter with reconnect/resync, writing raw JSONL with receive timestamps that Python
  compacts into Parquet), read API and dashboard.
* The deterministic risk guard and order manager therefore live in Python, next to the cost model
  used in backtests, so paper/live execution and validation share one implementation.

## Consequences
TS services never make trading decisions. A future live exchange order adapter is a Python
interface (`quantlab.execution`) with live mode disabled by default; a TS adapter could be added
behind the same contracts if operational needs justify it.

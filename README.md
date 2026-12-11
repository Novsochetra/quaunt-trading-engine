# AI Quant Research & Trading Lab

Research-driven quantitative platform for BTC/USDT (Binance Spot + USD-M perpetual, 1H primary /
4H context). It collects and measures market data, studies hypotheses, classifies regimes,
specifies and validates strategies, and paper trades. AI (Claude) assists with research and
documentation. **AI never places orders, approves strategies or bypasses risk controls.** Live
trading is **disabled by default**.

See [`docs/master_plan.md`](docs/master_plan.md) for the full plan,
[`docs/PROGRESS.md`](docs/PROGRESS.md) for status, [`docs/conventions.md`](docs/conventions.md)
for engineering rules and [`docs/adr/`](docs/adr) for decisions.

## Engines

| # | Engine | Package | Docs |
|---|---|---|---|
| 01 | Market Intelligence (archives/REST/WS, candles, trades, order book, derivatives, metrics, quality) | `quantlab.market`, `ts/market-collector` | [engine01](docs/engines/engine01_market_intelligence.md), [live collector](docs/engines/engine01_live_collector.md) |
| 02 | News & Event Intelligence (feeds, calendar, dedup, verification, point-in-time events) | `quantlab.news` | [engine02](docs/engines/engine02_news_events.md) |
| 03 | Market Research (hypotheses, PIT frames, statistics, event studies, critic, knowledge base) | `quantlab.research` | [engine03](docs/engines/engine03_market_research.md) |
| 04 | Market Regime (PIT features, rule baseline, walk-forward k-means/GMM/HMM) | `quantlab.regime` | [engine04](docs/engines/engine04_market_regime.md) |
| 05 | Strategy Research (specs, signals, cost model, backtests, parameter search) | `quantlab.strategy`, `quantlab.sim` | [engine05](docs/engines/engine05_strategy_research.md) |
| 06 | Validation & Risk (leakage, OOS, walk-forward, stress, approvals; deterministic risk guard, kill switch) | `quantlab.validation`, `quantlab.risk` | [validation](docs/engines/engine06_validation.md), [risk](docs/engines/engine06_risk.md) |
| 07 | Execution & Learning (paper workflow, idempotent orders, reconciliation, health, feedback) | `quantlab.execution` | [engine07](docs/engines/engine07_execution.md) |
| - | AI assistance layer (Claude; drafts only) | `quantlab.ai` | [ai layer](docs/engines/ai_layer.md) |
| - | Read API + React dashboard | `ts/api`, `ts/dashboard` | [api/dashboard](docs/engines/api_dashboard.md) |

## Safety model (enforced by tests)

* No engine imports the AI layer; AI output is stored as **draft** records for human review.
* AI can never approve a strategy (schema, code and DB); live eligibility requires a **human**.
* Every order needs an exact-version `TradingPermission` **and** an approved deterministic
  `RiskAssessment` (code + DB trigger). Fail closed on missing/stale data.
* Kill switch (DB + file override, fail-closed) blocks new exposure; exits remain possible.
* Live trading is off unless `QUANTLAB_LIVE_TRADING_ENABLED=true` *and* a human-approved live
  permission exists; the live adapter is a gated skeleton that has never sent a request.

## Quick start with real data

```bash
cd python
uv run quantlab db migrate
uv run quantlab market ingest-candles --market usdm_perp --interval 1h --start 2023-01-01
uv run quantlab market ingest-derivatives --start 2023-01-01
uv run quantlab news collect && uv run quantlab news calendar-sync
uv run quantlab regime classify --timeframe 1h --model rules --start 2023-01-01
uv run quantlab strategy backtest --strategy BTC-001 --version 1.0.0 --start 2023-04-01 --engine event_driven
uv run quantlab validation run --strategy BTC-001 --version 1.0.0 --stage methodology_review
scripts/live_dashboard.sh                # live dashboard on http://127.0.0.1:8710, new data each hour
```

Exact flags per command: `uv run quantlab <engine> <command> --help`. Daily/weekly/monthly
operations: [`docs/operations.md`](docs/operations.md) and `scripts/daily_pipeline.sh`.

## Repository layout

```
contracts/schemas/     canonical JSON Schema contracts (source of truth)
db/migrations/         SQL migrations (checksummed, ordered)
python/                quantlab package: engines 01-07, sim, risk, AI layer, CLI, tests
ts/contracts/          generated TS contract types + ajv validator
ts/*                   TS services (live market collector, API, dashboard)
docs/                  plan, progress, conventions, ADRs, engine docs
scripts/check.sh       full quality gate
```

## Prerequisites

Python 3.12+ with [uv](https://docs.astral.sh/uv/), Node 22+ with pnpm, PostgreSQL 16.

```bash
# database (local example)
createuser -P quantlab              # password: quantlab (dev only)
createdb -O quantlab quantlab && createdb -O quantlab quantlab_test
# role needs CREATEDB for isolated test databases:  ALTER ROLE quantlab CREATEDB;

pnpm install
(cd python && uv sync --all-extras)
cp .env.example .env                # then export the variables
(cd python && uv run quantlab db migrate)
```

## Development commands

| Task | Command |
|---|---|
| Regenerate contract types | `pnpm contracts:gen` |
| Full quality gate | `scripts/check.sh` |
| Python tests | `cd python && uv run pytest` |
| Python lint / types | `cd python && uv run ruff check src tests && uv run mypy src` |
| TS tests / types / lint | `pnpm test`, `pnpm typecheck`, `pnpm lint` |
| CLI help | `cd python && uv run quantlab --help` |

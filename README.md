# AI Quant Research & Trading Lab

Research-driven quantitative platform for BTC/USDT (Binance Spot + USD-M perpetual, 1H primary /
4H context). It collects and measures market data, studies hypotheses, classifies regimes,
specifies and validates strategies, and paper trades. AI (Claude) assists with research and
documentation. **AI never places orders, approves strategies or bypasses risk controls.** Live
trading is **disabled by default**.

See [`docs/master_plan.md`](docs/master_plan.md) for the full plan,
[`docs/PROGRESS.md`](docs/PROGRESS.md) for status, [`docs/conventions.md`](docs/conventions.md)
for engineering rules and [`docs/adr/`](docs/adr) for decisions.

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

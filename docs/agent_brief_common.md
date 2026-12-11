# Common brief for engine implementers (human or AI)

Repository: `/home/user/quant-lab` (git, branch `main`). Read before coding:
`docs/master_plan.md` (your engine's section + §5 shared standards + §13 contracts + §21 rules),
`docs/conventions.md`, `docs/adr/*.md`, `python/src/quantlab/common/*.py`,
`python/src/quantlab/contracts/registry.py`, relevant `contracts/schemas/*.schema.json`,
`python/tests/conftest.py`, `python/tests/foundation/*`.

## Rules
* Work only inside the paths you own (listed in your task). Other engineers work concurrently in
  the same tree on other engines: never edit, format or delete their files; never run git commands
  that change state (no commit/stash/checkout/reset) - the integrator commits.
* Do NOT edit `docs/PROGRESS.md`, `README.md`, `python/pyproject.toml`, root `package.json`,
  `python/tests/conftest.py` or foundation code. If you need a change there or a new dependency,
  say so in your final report. Installed Python deps: polars, pyarrow, numpy, scipy, statsmodels,
  scikit-learn, pydantic, psycopg, httpx, jsonschema, defusedxml, anthropic, pytest, hypothesis.
* Contracts: you may edit schemas listed as yours if genuinely needed (keep backward-compatible
  or bump `schema_version`), then run `pnpm contracts:gen` from the repo root and mention it.
* Migrations: only in your reserved number range in `db/migrations/`.
* CLI: expose commands via `python/src/quantlab/<pkg>/cli.py` with `register(subparsers)`
  (already auto-discovered by `quantlab/cli.py`); each sub-parser sets `func=handler(args)->int`.
* Never fabricate market data, news or results. Recorded fixtures must come from the real source
  (keep a README with URL + retrieval time next to fixtures). Synthetic test data must be generated
  inside tests and clearly named synthetic. No look-ahead: features use only closed bars <= t.
* Network: reachable from this environment: `data.binance.vision` (bulk archives, spot + USD-M),
  `data-api.binance.vision` (spot REST), `wss://data-stream.binance.vision` (spot WS),
  `www.federalreserve.gov`. Blocked: `api.binance.com`, `fapi.binance.com`, futures WS (HTTP 451).
  Unit/integration tests must not need network; network tests are marked `@pytest.mark.network`
  and skipped unless `QUANTLAB_NETWORK_TESTS=1`.
* Quality bar: `cd python && uv run ruff check src tests && uv run ruff format --check src tests
  && uv run mypy src && uv run pytest tests/<yours> tests/foundation tests/architecture` must pass
  for your code (mypy is strict). Other engineers' in-progress code may break unrelated tests; do
  not fix theirs - mention it. Do not weaken or skip tests to pass.
* Database tests: use the `db` / `database_url` fixtures (isolated temp DB per session) and mark
  `@pytest.mark.integration`.
* Document in `docs/engines/<your doc>.md`: responsibility & boundaries, module design, data flow,
  contracts in/out, DB tables, failure/recovery, security/observability, test plan, usage
  examples (CLI), known limitations, and an acceptance-criteria checklist with evidence (test names).
* Keep it simple: smallest complete design meeting the plan's acceptance criteria; no speculative
  abstractions.

## Final report (your last message, <= 400 words)
What was implemented; files created/changed; decisions; exact test/lint/type results (counts);
known limitations; anything the integrator must do (deps, contract changes, conflicts).

# Engineering Conventions

Binding for all code in this repository (humans and AI assistants). Derived from master plan §5 and §21.

## Layout

| Path | Purpose |
|---|---|
| `contracts/schemas/*.schema.json` | **Canonical** inter-engine contracts (JSON Schema 2020-12). |
| `python/src/quantlab/contracts/generated/` | Generated Pydantic models (never hand-edit; `pnpm contracts:gen`). |
| `ts/contracts/src/generated.ts` | Generated TypeScript types (never hand-edit). |
| `python/src/quantlab/common/` | Time, config, logging, hashing, provenance, DB, dataset store, contract store. |
| `python/src/quantlab/<engine>/` | Engine packages (see table below). |
| `db/migrations/NNNN_name.sql` | Plain SQL migrations, checksummed, applied in order. |
| `docs/engines/engineNN_*.md` | Engine README: design, modules, usage, limitations, acceptance checklist. |
| `docs/adr/` | Architecture decision records. |

| Package | Engine | Migration range |
|---|---|---|
| `common`, `contracts` | Foundation | 0001-0099 |
| `market` | 01 Market Intelligence (+ `ts/market-collector`) | 0100-0199 |
| `news` | 02 News & Event Intelligence | 0200-0299 |
| `research` | 03 Market Research | 0300-0399 |
| `regime` | 04 Market Regime | 0400-0499 |
| `strategy`, `sim` | 05 Strategy Research (+ shared simulation/cost model) | 0500-0599 |
| `validation`, `risk` | 06 Validation & Risk | 0600-0699 |
| `execution` | 07 Execution & Learning | 0700-0799 |
| `ai` | AI assistance layer (cross-cutting) | 0800-0899 |
| `ts/api`, dashboard | API & dashboard | 0900-0999 |

Import direction is enforced by `python/tests/architecture/test_boundaries.py`. **No engine imports
`quantlab.ai`.**

## Time

* All timestamps are timezone-aware UTC; naive datetimes raise. Contracts use ISO-8601 with `Z`.
* Candle `open_time = t` covers `[t, t+interval)`; `close_time = t+interval` (exclusive). Binance's
  `close_time` (`t+interval-1ms`) is normalised on ingestion.
* Information from a bar is usable only at/after its `close_time`. Features at bar *i* may use bars
  `<= i` only. Labels/forward returns use bars `> i` and must never feed features.
* Keep event/exchange time, receive time, publication time and discovery time as separate fields.

## Data integrity

* Raw data is stored separately (`layer='raw'`) from normalized and derived data, via
  `quantlab.common.datasets.DatasetStore` (immutable, SHA-256 verified, idempotent).
* Never silently fill missing observations. Missing → `null` + status `unavailable`, and reported
  in a `DataQualityReport`.
* Exchange prices/quantities in contracts are decimal strings (`DecimalString`); analytical metrics
  are floats with an explicit unit.
* Every derived metric has a registered `FeatureDefinition` (`name@version`); formula changes bump
  the version.

## Contracts

* Payloads crossing an engine boundary or persisted go through `quantlab.contracts.to_payload` /
  `from_payload` (validates against canonical JSON Schema).
* `quantlab.common.contract_store.publish` persists records append-only and idempotently.
* Changing a contract: edit the JSON Schema, bump its `schema_version` const when the change is
  breaking, run `pnpm contracts:gen`, update tests. Generated-code drift fails the test suite.

## Determinism & reproducibility

* Quantitative code is pure and deterministic; randomness requires an explicit seed parameter.
* Results record dataset refs (id, version, hash), date range, instrument/timeframe, feature
  versions, code commit (`quantlab.common.provenance.code_commit`), parameters, costs, seeds.
* Failed and rejected experiments/strategies are retained, never deleted.

## AI boundaries

* AI output is stored as `AIOutputRecord` with status `draft` until a human reviews it.
* AI never: places/modifies orders, approves strategies (schema-enforced), overrides risk checks,
  marks findings proven, labels news verified, invents data.

## Testing

* `pytest` (Python) and `vitest` (TS). Integration tests use an isolated temporary PostgreSQL
  database per session (see `python/tests/conftest.py`), mark them `@pytest.mark.integration`.
* Tests needing internet are marked `network` and are opt-in (`QUANTLAB_NETWORK_TESTS=1`); all
  other tests use recorded fixtures under `python/tests/<engine>/fixtures/` captured from the real
  source (provenance noted in a README next to them). Never invent fixture values that pretend to
  be real market data - synthetic data must be clearly synthetic (generated in the test).
* Do not skip, weaken or delete failing tests to make a build pass.
* Full gate: `scripts/check.sh` (lint, format, mypy strict, tsc, all tests).

# ADR 0003 - Canonical JSON Schema contracts with generated Python/TS types

* Status: accepted (2026-12-11)

## Decision
`contracts/schemas/*.schema.json` (Draft 2020-12) are the single source of truth. Pydantic v2
models (datamodel-code-generator) and TypeScript types (json-schema-to-typescript) are generated;
a drift test fails if generated code is stale. Runtime validation always uses the canonical
schema (`jsonschema` / `ajv`), because some rules cannot be expressed in generated types
(e.g. `StrategyApproval`: an AI actor can never approve; `controlled_live_eligible` requires a
human approver; UTC-`Z` timestamp pattern).

Every contract has `schema_version` (const, defaulted) and a `provenance` block.

## Consequences
Breaking changes require a `schema_version` bump and regenerated code. Persisted payloads keep
their version, so readers can handle old records.

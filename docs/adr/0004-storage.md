# ADR 0004 - PostgreSQL metadata + immutable content-addressed Parquet

* Status: accepted (2026-12-11)

## Decision
* Large time series (candles, trades, depth, derivatives) are Parquet files written once through
  `DatasetStore`: version allocation under an advisory lock, SHA-256 content hash registered in
  `dataset_versions`, files made read-only, hash verified on read, idempotent on identical content.
* PostgreSQL stores metadata, contract records, research/strategy/validation/execution records.
* Migrations are plain SQL, applied in order with checksums; editing an applied migration is an
  error. Number ranges are reserved per engine (see `docs/conventions.md`).
* `contract_records` and `audit_logs` are append-only (trigger-enforced).

## Consequences
Research results can cite exact dataset versions/hashes. Storage grows with versions; compaction
or retention is an explicit future decision.

# ADR 0001 - Modular monolith in a single monorepo

* Status: accepted (2026-12-11)

## Context
The plan (§2.2, §21) requires seven engines with clear boundaries but explicitly rejects early
microservices/Kubernetes.

## Decision
One repository: a Python package `quantlab` (one subpackage per engine), a pnpm TypeScript
workspace under `ts/`, canonical contracts under `contracts/`, SQL migrations under `db/`.
Engines communicate through validated contract payloads persisted in PostgreSQL
(`contract_records` plus engine tables) and immutable Parquet datasets - not by sharing internal
state. Import direction between engine packages is enforced by an architecture test.

## Consequences
Single deploy unit and simple local development. Engines can be split into services later along
the existing contract boundaries without changing the contracts.

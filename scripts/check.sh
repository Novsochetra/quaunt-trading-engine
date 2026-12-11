#!/usr/bin/env bash
# Full quality gate: contracts drift, lint, format, type checks and all tests (Python + TS).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
echo "== contracts drift (TS)";   pnpm --filter @quantlab/contracts gen:check
echo "== biome (TS lint+format)"; pnpm exec biome check ts
echo "== TS typecheck";            pnpm -r typecheck
echo "== TS tests";                pnpm -r test
cd python
echo "== ruff";                    uv run ruff check src tests
echo "== ruff format";             uv run ruff format --check src tests
echo "== mypy (strict)";           uv run mypy src
echo "== pytest";                  uv run pytest -q
echo "ALL CHECKS PASSED"

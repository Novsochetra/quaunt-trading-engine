#!/usr/bin/env bash
# Hourly paper step (Engine 07 forward mode) for every strategy version that holds an ACTIVE paper
# TradingPermission issued by Engine 06. With no such permission it reports that and exits 0.
# Safe to run repeatedly (paper-step is idempotent per bar). Cron example: docs/operations.md.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export QUANTLAB_DATABASE_URL="${QUANTLAB_DATABASE_URL:-postgresql://quantlab:quantlab@localhost:5432/quantlab}"
export QUANTLAB_DATA_DIR="${QUANTLAB_DATA_DIR:-$ROOT/data}"
cd "$ROOT/python"
# No mapfile: stock macOS has bash 3.2.
PAPER="$(uv run --quiet python "$ROOT/scripts/pipeline_helpers.py" paper-permissions)"
if [[ -z "$PAPER" ]]; then
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) no active paper TradingPermission - nothing to paper trade"
  exit 0
fi
while read -r sid ver <&3; do
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) paper step $sid@$ver"
  uv run --quiet quantlab execution paper-step --strategy "$sid" --version "$ver"
done 3<<<"$PAPER"

#!/usr/bin/env bash
# DESTRUCTIVE: drop and rebuild the development database `quantlab` from real data.
#
# Drops `quantlab` (and the stray `quantlab_live_demo`), recreates it (owner `quantlab`), migrates
# and re-runs the real-data workflow end to end:
#   Engine 01 market ingestion 2023-01-01 -> now (Parquet under $QUANTLAB_DATA_DIR is
#             content-addressed and re-registered idempotently; archive zips are cached)
#   Engine 02 calendars + news + verification + EventStudyRequest for the 2026-12-09 FOMC decision
#   Engine 03 the two pre-registered real studies (study-run)
#   Engine 04 regime classification (rules = default, hmm = research alternative)
#   Engine 05 registration of the built-in specs (actor system:bootstrap), in-sample exploration
#             backtests, candidates (never an `ai:` registrant)
#   Engine 06 validation (exploratory_backtest, then methodology_review), outcomes applied
#             through the lifecycle - whatever they are; no approval is fabricated
#   Engine 07 refusal demo: paper replay without a permission => no orders
#   AI layer  daily brief only with ANTHROPIC_API_KEY (real Claude); otherwise skipped
#
# Requires: PostgreSQL reachable with the `quantlab` role (CREATEDB), network access to
# data.binance.vision / data-api.binance.vision and the news sources (cached archives are reused).
# Usage: CONFIRM_REBUILD=yes scripts/rebuild_dev_db.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ADMIN_URL="${QUANTLAB_ADMIN_URL:-postgresql://quantlab:quantlab@localhost:5432/postgres}"
export QUANTLAB_DATABASE_URL="${QUANTLAB_DATABASE_URL:-postgresql://quantlab:quantlab@localhost:5432/quantlab}"
export QUANTLAB_DATA_DIR="${QUANTLAB_DATA_DIR:-$ROOT/data}"
DB_NAME="${QUANTLAB_DATABASE_URL##*/}"
START="2023-01-01"
# Engine 06 split (pre-declared once per version) and the exploration window = in-sample only.
IS_START="2023-03-01T00:00:00Z"; IS_END="2025-07-01T00:00:00Z"
OOS_START="2025-07-01T00:00:00Z"; OOS_END="2026-11-30T00:00:00Z"
STRATEGIES=(BTC-001 BTC-002 BTC-003 BTC-004)
ACTOR="system:bootstrap"
VALIDATOR="system:engine06.validation"

if [[ "${CONFIRM_REBUILD:-}" != "yes" ]]; then
  echo "refusing: this drops database '$DB_NAME'. Re-run with CONFIRM_REBUILD=yes" >&2
  exit 2
fi

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
ql() { (cd "$ROOT/python" && uv run --quiet quantlab "$@"); }
trap 'log "FAILED at line $LINENO"' ERR

log "== drop + create $DB_NAME"
psql "$ADMIN_URL" -v ON_ERROR_STOP=1 -q <<SQL
DROP DATABASE IF EXISTS "$DB_NAME" WITH (FORCE);
DROP DATABASE IF EXISTS quantlab_live_demo WITH (FORCE);
CREATE DATABASE "$DB_NAME" OWNER quantlab;
SQL
ql db migrate

log "== Engine 01: market data $START -> now"
for market in spot usdm_perp; do
  rest_flag=(); [[ "$market" == "usdm_perp" ]] && rest_flag=(--no-rest)
  for interval in 1h 4h; do
    ql market ingest-candles --market "$market" --interval "$interval" --start "$START" "${rest_flag[@]}"
    ql market backfill --market "$market" --interval "$interval" "${rest_flag[@]}"
  done
done
ql market ingest-derivatives --start "$START" \
  --kinds funding,open_interest,mark_price,index_price,premium_index
ql market register-features
ql market snapshot --market spot --interval 1h --with-book
ql market snapshot --market usdm_perp --interval 1h
ql market derivatives-snapshot --interval 1h

log "== Engine 02: calendars, news, verification"
ql news calendar-sync
ql news collect
ql news calendar-sync        # second sync learns official release links (point-in-time revisions)
ql news verify
FOMC_EVENT="$(psql "$QUANTLAB_DATABASE_URL" -Atc "SELECT event_id FROM news_events
  WHERE category='monetary_policy' AND scheduled AND event_type='rate_decision'
    AND available_at >= '2026-12-09' AND available_at < '2026-12-10' ORDER BY event_id LIMIT 1")"
if [[ -n "$FOMC_EVENT" ]]; then
  ql news event-study-request --event-id "$FOMC_EVENT" --symbol BTCUSDT --market-type spot \
    --timeframe 1h --pre 24 --post 72
else
  log "no FOMC 2026-12-09 rate-decision event found; no EventStudyRequest created"
fi

log "== Engine 03: pre-registered real studies"
ql research study-run --name vol_compression
ql research study-run --name oi_trend

log "== Engine 04: regimes (rules default, hmm alternative)"
ql regime classify --timeframe 1h --model rules --start "$START"
ql regime classify --timeframe 1h --model hmm --start "$START"

log "== Engine 05: registration ($ACTOR) + in-sample exploration backtests"
ql strategy register-features
ql strategy register --builtin all --actor "$ACTOR"
declare -A RUN
for sid in "${STRATEGIES[@]}" BENCH-001; do
  out="$(ql strategy backtest --strategy "$sid" --version 1.0.0 --start "$IS_START" \
    --end "$IS_END" --engine event_driven --purpose exploration --actor "$ACTOR")"
  echo "$out"
  RUN[$sid]="$(jq -r .run_id <<<"$out")"
done
declare -A CAND
for sid in "${STRATEGIES[@]}"; do
  out="$(ql strategy candidate --strategy "$sid" --version 1.0.0 --runs "${RUN[$sid]}" \
    --stage exploratory_backtest --actor "$ACTOR" \
    --notes "dev-DB rebuild: in-sample exploration run, 1 parameter set (spec defaults)")"
  CAND[$sid]="$(jq -r .candidate_id <<<"$out")"
  log "candidate $sid ${CAND[$sid]}"
done

log "== Engine 06: validation (outcomes applied as they are)"
validate() {  # sid stage [candidate]
  local sid=$1 stage=$2 cand=${3:-}
  local args=(--strategy "$sid" --version 1.0.0 --stage "$stage" --actor "$VALIDATOR" --apply
    --is-start "$IS_START" --is-end "$IS_END" --oos-start "$OOS_START" --oos-end "$OOS_END"
    --wf-train-bars 4380 --wf-test-bars 2190 --wf-step-bars 2190 --wf-embargo-bars 168)
  [[ -n "$cand" ]] && args+=(--candidate "$cand")
  # exit 1 = the report did not pass (expected); 2 = invalid request (a real error)
  local rc=0
  ql validation run "${args[@]}" || rc=$?
  if [[ $rc -eq 2 ]]; then log "validation request invalid for $sid $stage"; return 2; fi
  return 0
}
for sid in "${STRATEGIES[@]}"; do
  validate "$sid" exploratory_backtest "${CAND[$sid]}"
  stage="$(ql validation status --strategy "$sid" --version 1.0.0 | jq -r .stage)"
  if [[ "$stage" == "exploratory_backtest" ]]; then
    validate "$sid" methodology_review "${CAND[$sid]}"
  fi
done
validate BENCH-001 exploratory_backtest

log "== Engine 07: refusal demo (no paper permission => no orders)"
ql validation permissions --active
# BTC-002 (rejected by Engine 06, no permission) emits entries in this window, so the replay
# shows blocked_permission cycles; a strategy that only holds would prove nothing.
ql execution paper-run --strategy BTC-002 --version 1.0.0 \
  --start 2026-11-01T00:00:00Z --end 2026-11-03T00:00:00Z --label refusal-demo
ql execution orders --session "$(ql execution sessions | jq -r '[.[] | select(.label=="refusal-demo")][-1].session_id')"

log "== AI layer: daily brief"
if [[ -n "${ANTHROPIC_API_KEY:-}" ]]; then
  ql ai brief --date "$(date -u +%Y-%m-%d)" --provider anthropic
else
  log "SKIPPED: ANTHROPIC_API_KEY not set (no briefing generated; never faked)"
fi
log "== rebuild complete"

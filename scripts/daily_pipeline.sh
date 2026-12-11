#!/usr/bin/env bash
# Daily operating workflow (master plan §17 "Daily workflow") on the development database.
#
#   1 migrate                    5 regime classification (rules, default model; incremental)
#   2 market data (Engine 01)    6 sourced market briefing (AI layer; real Claude only)
#   3 news + calendar (Eng. 02)  7 paper step for strategies holding a valid paper permission
#   4 market snapshots           8 data-health summary
#
# Idempotent: every step can be re-run (content-addressed datasets, idempotent ingestion,
# append-only stores that skip known records). Fails fast: the first failing step stops the run
# with a non-zero exit code and the step name in the log.
#
# Environment (all optional):
#   QUANTLAB_DATABASE_URL   default postgresql://quantlab:quantlab@localhost:5432/quantlab
#   QUANTLAB_DATA_DIR       default <repo>/data
#   PIPELINE_LOOKBACK_DAYS  candle re-check window, default 7 (gaps older than that: backfill)
#   PIPELINE_LOG_DIR        default $QUANTLAB_DATA_DIR/logs
#   PIPELINE_SKIP_NETWORK=1 skip the steps that need the network (market + news ingestion)
#   ANTHROPIC_API_KEY       enables the real Claude briefing; without it the step is skipped
#
# Usage: scripts/daily_pipeline.sh            (cron example in docs/operations.md)
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export QUANTLAB_DATABASE_URL="${QUANTLAB_DATABASE_URL:-postgresql://quantlab:quantlab@localhost:5432/quantlab}"
export QUANTLAB_DATA_DIR="${QUANTLAB_DATA_DIR:-$ROOT/data}"
LOOKBACK_DAYS="${PIPELINE_LOOKBACK_DAYS:-7}"
LOG_DIR="${PIPELINE_LOG_DIR:-$QUANTLAB_DATA_DIR/logs}"
SKIP_NETWORK="${PIPELINE_SKIP_NETWORK:-0}"

mkdir -p "$LOG_DIR"
RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)"
LOG="$LOG_DIR/daily_pipeline_$RUN_ID.log"
exec > >(tee -a "$LOG") 2>&1

# Only one pipeline at a time (cron overlap guard).
exec 9>"$LOG_DIR/daily_pipeline.lock"
if ! flock -n 9; then
  echo "another daily pipeline run holds $LOG_DIR/daily_pipeline.lock; exiting" >&2
  exit 75
fi

CURRENT_STEP="init"
log() { printf '%s [%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$CURRENT_STEP" "$*"; }
on_error() {
  local code=$?
  log "FAILED (exit $code) - pipeline stopped; see $LOG"
  exit "$code"
}
trap on_error ERR

ql() { (cd "$ROOT/python" && uv run --quiet quantlab "$@"); }
helper() { (cd "$ROOT/python" && uv run --quiet python "$ROOT/scripts/pipeline_helpers.py" "$@"); }
step() {
  CURRENT_STEP="$1"
  log "start"
  SECONDS=0
}
done_step() { log "ok (${SECONDS}s)"; }

# GNU date: start of the lookback window and of the previous month (funding is published as
# monthly archives only, so the derivatives window must include the whole previous month).
TODAY="$(date -u +%Y-%m-%d)"
CANDLE_START="$(date -u -d "$TODAY - $LOOKBACK_DAYS days" +%Y-%m-%d)"
DERIV_START="$(date -u -d "$(date -u +%Y-%m-01) - 1 month" +%Y-%m-%d)"

CURRENT_STEP="pipeline"
log "run $RUN_ID db=${QUANTLAB_DATABASE_URL##*@} data_dir=$QUANTLAB_DATA_DIR log=$LOG"

# 1 ------------------------------------------------------------------------------- migrations
step "migrate"
ql db migrate
done_step

# 2 ------------------------------------------------------------------- market data (Engine 01)
if [[ "$SKIP_NETWORK" == "1" ]]; then
  CURRENT_STEP="market"; log "skipped (PIPELINE_SKIP_NETWORK=1)"
else
  for market in spot usdm_perp; do
    # USD-M REST (fapi) is geo-blocked here: perp candles come from the daily archives only.
    rest_flag=(); [[ "$market" == "usdm_perp" ]] && rest_flag=(--no-rest)
    for interval in 1h 4h; do
      step "market.ingest_candles.$market.$interval"
      ql market ingest-candles --market "$market" --interval "$interval" \
        --start "$CANDLE_START" "${rest_flag[@]}"
      done_step
      step "market.backfill.$market.$interval"
      ql market backfill --market "$market" --interval "$interval" "${rest_flag[@]}"
      done_step
    done
  done
  step "market.ingest_derivatives"
  ql market ingest-derivatives --start "$DERIV_START" \
    --kinds funding,open_interest,mark_price,index_price,premium_index
  done_step
fi

# Quality reports over the lookback window (the ingestion jobs also write one per run).
for market in spot usdm_perp; do
  step "market.quality_report.$market"
  ql market quality-report --market "$market" --interval 1h --kind candles --start "$CANDLE_START"
  done_step
done
step "market.register_features"
ql market register-features
done_step

# 3 ------------------------------------------------------------ news + calendars (Engine 02)
if [[ "$SKIP_NETWORK" == "1" ]]; then
  CURRENT_STEP="news"; log "skipped (PIPELINE_SKIP_NETWORK=1)"
else
  step "news.calendar_sync"
  ql news calendar-sync
  done_step
  step "news.collect"
  ql news collect
  done_step
fi
step "news.verify"
ql news verify
done_step

# 4 ------------------------------------------------------------------ snapshots (Engine 01)
step "market.snapshot.spot"
if [[ "$SKIP_NETWORK" == "1" ]]; then
  ql market snapshot --market spot --interval 1h
else
  ql market snapshot --market spot --interval 1h --with-book
fi
done_step
step "market.snapshot.usdm_perp"
ql market snapshot --market usdm_perp --interval 1h
done_step
step "market.derivatives_snapshot"
ql market derivatives-snapshot --interval 1h
done_step

# 5 ------------------------------------------------------------- regime (Engine 04, default)
step "regime.classify.rules"
REGIME_START="$(helper regime-start rules)"
log "incremental window starts $REGIME_START (labels use the full stored history)"
ql regime classify --timeframe 1h --model rules --start "$REGIME_START"
done_step
step "regime.latest"
ql regime latest --model rules --stored
done_step

# 6 ------------------------------------------------------------- market briefing (AI layer)
step "ai.brief"
if [[ -n "${ANTHROPIC_API_KEY:-}" ]]; then
  # Stored as a DRAFT AIOutputRecord; a human reviews it with `quantlab ai review`.
  ql ai brief --date "$TODAY" --provider anthropic
  done_step
else
  log "SKIPPED: ANTHROPIC_API_KEY is not set - no briefing is generated (never faked)."
fi

# 7 ----------------------------------------------------------------- paper step (Engine 07)
step "execution.paper_step"
mapfile -t PAPER < <(helper paper-permissions)
if [[ ${#PAPER[@]} -eq 0 ]]; then
  log "no strategy version holds an active paper TradingPermission - nothing to paper trade"
else
  for entry in "${PAPER[@]}"; do
    read -r sid ver <<<"$entry"
    log "paper step $sid@$ver"
    ql execution paper-step --strategy "$sid" --version "$ver"
  done
fi
ql execution kill-switch-status
done_step

# 8 ------------------------------------------------------------------------ data-health summary
step "summary"
helper health
done_step

CURRENT_STEP="pipeline"
log "completed run $RUN_ID"

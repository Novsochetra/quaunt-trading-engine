#!/usr/bin/env bash
# One command for live mode: database, dashboard and hourly data updates. Ctrl+C stops the
# dashboard and the updates; the database keeps running.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export QUANTLAB_DATABASE_URL="${QUANTLAB_DATABASE_URL:-postgresql://quantlab:quantlab@localhost:5432/quantlab}"
export QUANTLAB_DATA_DIR="${QUANTLAB_DATA_DIR:-$ROOT/data}"
export QUANTLAB_API_PORT="${QUANTLAB_API_PORT:-8710}"
export QUANTLAB_API_HOST=127.0.0.1
export QUANTLAB_LIVE_TRADING_ENABLED=false

URL="http://127.0.0.1:$QUANTLAB_API_PORT"
STATUS_FILE="$QUANTLAB_DATA_DIR/live_updates.json"
RETRY_SECONDS=300
SECONDS_AFTER_HOUR=300

api_pid=""
update_pid=""
finished_at=null

say() { printf '%s  %s\n' "$(date +%H:%M:%S)" "$*"; }

helper() { (cd "$ROOT/python" && uv run --quiet python "$ROOT/scripts/pipeline_helpers.py" "$@"); }

write_status() {
  local state=$1 next_run_at=$2

  # Rename, so the dashboard never reads a half-written file.
  printf '{"state":"%s","pid":%d,"finished_at":%s,"next_run_at":%s}\n' \
    "$state" "$$" "$finished_at" "$next_run_at" >"$STATUS_FILE.tmp"
  mv "$STATUS_FILE.tmp" "$STATUS_FILE"
}

stop_all() {
  trap - EXIT INT TERM

  [[ -z "$update_pid" ]] || kill "$update_pid" 2>/dev/null || true
  [[ -z "$api_pid" ]] || kill "$api_pid" 2>/dev/null || true
  write_status off null

  say "Dashboard and updates are off."
}

ensure_port_is_free() {
  if curl -s -o /dev/null -m 2 "$URL/"; then
    say "A dashboard is already on at $URL. Stop it first (Ctrl+C in its terminal)."
    exit 1
  fi
}

ensure_database() {
  if helper db-ready; then
    return
  fi

  if command -v brew >/dev/null && brew list postgresql@16 >/dev/null 2>&1; then
    say "Starting the database..."
    brew services run postgresql@16 >/dev/null
  fi

  for _ in 1 2 3 4 5 6 7 8 9 10; do
    if helper db-ready; then
      return
    fi
    sleep 1
  done

  say "The database does not answer. Start PostgreSQL, then try again."
  exit 1
}

build_dashboard() {
  local build_log="$QUANTLAB_DATA_DIR/logs/dashboard_build.log"

  say "Building the dashboard..."
  if ! (cd "$ROOT" && pnpm --filter @quantlab/api build && pnpm --filter @quantlab/dashboard build) >"$build_log" 2>&1; then
    say "The build failed. See $build_log"
    exit 1
  fi
}

start_dashboard() {
  node "$ROOT/ts/api/dist/main.js" >"$QUANTLAB_DATA_DIR/logs/dashboard.log" 2>&1 &
  api_pid=$!

  until curl -s -o /dev/null -m 2 "$URL/"; do
    ensure_dashboard_runs
    sleep 1
  done

  say "Dashboard is on: $URL"
  if [[ -t 1 ]] && command -v open >/dev/null; then
    open "$URL"
  fi
}

ensure_dashboard_runs() {
  if ! kill -0 "$api_pid" 2>/dev/null; then
    say "The dashboard stopped. See $QUANTLAB_DATA_DIR/logs/dashboard.log"
    exit 1
  fi
}

update_data() {
  write_status updating null
  say "Getting new data..."

  # Without the key the hourly run skips the AI briefing, which would cost money 24 times a day.
  env -u ANTHROPIC_API_KEY "$ROOT/scripts/daily_pipeline.sh" >/dev/null 2>&1 &
  update_pid=$!

  local exit_code=0
  wait "$update_pid" || exit_code=$?
  update_pid=""

  return "$exit_code"
}

next_hourly_run() {
  local now=$1
  local next=$((now / 3600 * 3600 + SECONDS_AFTER_HOUR))

  if ((next <= now)); then
    next=$((next + 3600))
  fi

  echo "$next"
}

# Compares clock times instead of one long sleep, so an update is not missed while the Mac sleeps.
wait_until() {
  local target=$1

  while (($(date +%s) < target)); do
    ensure_dashboard_runs
    sleep 2
  done
}

run_updates() {
  local next_run_at

  while true; do
    if update_data; then
      finished_at="$(date +%s)"
      next_run_at="$(next_hourly_run "$finished_at")"
      write_status waiting "$next_run_at"
      say "New data is in. The next update is within the hour."
    else
      next_run_at=$(($(date +%s) + RETRY_SECONDS))
      write_status failed "$next_run_at"
      say "The update failed. Next try in 5 minutes. See the newest file in $QUANTLAB_DATA_DIR/logs"
    fi

    wait_until "$next_run_at"
  done
}

mkdir -p "$QUANTLAB_DATA_DIR/logs"
ensure_port_is_free

trap stop_all EXIT
trap 'exit 0' INT TERM

ensure_database
build_dashboard
start_dashboard
run_updates

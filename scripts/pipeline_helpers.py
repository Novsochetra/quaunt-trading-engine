"""Read-only helpers for ``scripts/daily_pipeline.sh`` (run with ``uv run --project python``).

Commands:
  regime-start MODEL [INSTRUMENT] [TIMEFRAME]
      ISO start for an incremental regime classification: one day before the newest stored
      observation of MODEL (labels are computed on the whole history anyway, re-classifying an
      already stored window inserts nothing), or 2023-01-01 when nothing is stored yet.
  paper-permissions
      One line ``<strategy_id> <version>`` per strategy version holding an ACTIVE (unrevoked,
      unexpired) *paper* TradingPermission issued by Engine 06's lifecycle.
  health
      Data-health summary: latest dataset versions, latest quality report per dataset, news
      source fetch status, stored regimes, kill switch, AI drafts awaiting review.
  days-before DATE DAYS / previous-month-start DATE
      Date arithmetic (YYYY-MM-DD) that does not depend on GNU ``date -d`` (absent on macOS).
  db-ready
      Exit 0 when the database accepts connections, 1 otherwise.
  lock-fd FD
      Take an exclusive non-blocking ``flock`` on a descriptor inherited from the calling shell
      (macOS has no ``flock`` command). Exit 75 when another process holds it.

Nothing here writes to the database.
"""

from __future__ import annotations

import fcntl
import sys
from datetime import UTC, date, timedelta
from typing import Any

import psycopg

from quantlab.common.config import load_settings
from quantlab.common.db import connect
from quantlab.common.timeutils import system_clock, to_iso_z
from quantlab.risk import read_kill_switch
from quantlab.validation import lifecycle

DEFAULT_INSTRUMENT = "binance:usdm_perp:BTCUSDT"
FIRST_DAY = "2023-01-01T00:00:00Z"
EXIT_LOCK_HELD = 75  # EX_TEMPFAIL


def regime_start(model: str, instrument: str, timeframe: str) -> str:
    model_id = f"regime_{model}"
    with connect(load_settings().database_url) as conn:
        row = conn.execute(
            """SELECT max(feature_timestamp) AS t FROM regime_observations
               WHERE instrument_id=%s AND timeframe=%s AND model_id=%s""",
            (instrument, timeframe, model_id),
        ).fetchone()
    t = row["t"] if row else None
    if t is None:
        return FIRST_DAY
    start = t.astimezone(UTC) - timedelta(days=1)
    return to_iso_z(start.replace(minute=0, second=0, microsecond=0))


def paper_permissions() -> list[str]:
    with connect(load_settings().database_url) as conn:
        perms = lifecycle.list_permissions(conn, active_only=True, now=system_clock())
    seen: list[str] = []
    for p in perms:
        if str(p.mode) != "paper":
            continue
        line = f"{p.strategy.strategy_id} {p.strategy.strategy_version}"
        if line not in seen:
            seen.append(line)
    return seen


def days_before(day: str, days: str) -> str:
    return (date.fromisoformat(day) - timedelta(days=int(days))).isoformat()


def previous_month_start(day: str) -> str:
    last_of_previous = date.fromisoformat(day).replace(day=1) - timedelta(days=1)
    return last_of_previous.replace(day=1).isoformat()


def db_ready() -> int:
    try:
        with connect(load_settings().database_url):
            return 0
    except psycopg.OperationalError:
        return 1


def lock_fd(fd: int) -> int:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return EXIT_LOCK_HELD
    return 0


def _rows(conn: Any, sql: str) -> list[dict[str, Any]]:
    return list(conn.execute(sql).fetchall())


def health() -> int:
    settings = load_settings()
    now = system_clock()
    print(f"data health summary at {to_iso_z(now)}")
    with connect(settings.database_url) as conn:
        print("\n# latest normalized market datasets")
        for r in _rows(
            conn,
            """SELECT DISTINCT ON (dataset_id) dataset_id, dataset_version, row_count, time_end
                 FROM dataset_versions
                WHERE layer='normalized' AND dataset_kind NOT IN ('agg_trades', 'book_depth')
                ORDER BY dataset_id, dataset_version DESC""",
        ):
            age = "" if r["time_end"] is None else f"  last={to_iso_z(r['time_end'])}"
            print(f"  {r['dataset_id']}@v{r['dataset_version']}  rows={r['row_count']}{age}")
        print("\n# latest data quality report per dataset")
        bad = 0
        for r in _rows(
            conn,
            """SELECT DISTINCT ON (dataset_id) dataset_id, status, missing_count, stale,
                      checked_at
                 FROM data_quality_reports WHERE dataset_id IS NOT NULL
                ORDER BY dataset_id, checked_at DESC""",
        ):
            bad += r["status"] == "fail"
            print(
                f"  {r['status']:<5} {r['dataset_id']}  missing={r['missing_count']} "
                f"stale={r['stale']}  checked={to_iso_z(r['checked_at'])}"
            )
        print("\n# news sources (enabled)")
        for r in _rows(
            conn,
            """SELECT source_id, last_fetch_status, last_fetch_at FROM news_sources
                WHERE enabled ORDER BY source_id""",
        ):
            at = "-" if r["last_fetch_at"] is None else to_iso_z(r["last_fetch_at"])
            print(f"  {r['source_id']:<28} {r['last_fetch_status'] or '-':<10} {at}")
        print("\n# stored regimes (latest per model)")
        for r in _rows(
            conn,
            """SELECT DISTINCT ON (model_id) model_id, instrument_id, timeframe, regime_label,
                      feature_timestamp
                 FROM regime_observations ORDER BY model_id, feature_timestamp DESC""",
        ):
            print(
                f"  {r['model_id']:<14} {r['instrument_id']} {r['timeframe']} "
                f"{to_iso_z(r['feature_timestamp'])} {r['regime_label']}"
            )
        drafts = _rows(conn, "SELECT count(*) AS n FROM ai_outputs WHERE status='draft'")[0]["n"]
        print(f"\n# AI outputs awaiting human review: {drafts}")
        ks = read_kill_switch(conn, settings.data_dir)
        print(f"# kill switch: {'ENGAGED' if ks.engaged else 'not engaged'}")
    print(f"# quality reports with status=fail (latest per dataset): {bad}")
    return 0


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "regime-start":
        model = rest[0] if rest else "rules"
        inst = rest[1] if len(rest) > 1 else DEFAULT_INSTRUMENT
        tf = rest[2] if len(rest) > 2 else "1h"
        print(regime_start(model, inst, tf))
        return 0
    if cmd == "paper-permissions":
        for line in paper_permissions():
            print(line)
        return 0
    if cmd == "days-before":
        print(days_before(rest[0], rest[1]))
        return 0
    if cmd == "previous-month-start":
        print(previous_month_start(rest[0]))
        return 0
    if cmd == "db-ready":
        return db_ready()
    if cmd == "lock-fd":
        return lock_fd(int(rest[0]))
    if cmd == "health":
        return health()
    print(f"unknown command {cmd!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

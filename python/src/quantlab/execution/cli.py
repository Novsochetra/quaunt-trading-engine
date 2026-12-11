"""``quantlab execution ...`` commands (Engine 07).

Exit codes: 0 success, 1 refused / halted / not found, 2 invalid input.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from quantlab.common.config import load_settings
from quantlab.common.datasets import DatasetStore
from quantlab.common.db import connect
from quantlab.common.timeutils import parse_utc, system_clock
from quantlab.contracts import to_payload
from quantlab.execution import journal
from quantlab.execution.reports import strategy_health_report
from quantlab.execution.service import DEFAULT_LATENCY_MS, paper_run, paper_step
from quantlab.risk import kill_switch_status
from quantlab.strategy import registry
from quantlab.strategy.data import load_strategy_data


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, sort_keys=True, default=str))


def _utc(raw: str) -> datetime:
    try:
        return parse_utc(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid UTC time {raw!r}") from exc


def _decimal(raw: str) -> Decimal:
    try:
        d = Decimal(raw)
    except InvalidOperation as exc:
        raise argparse.ArgumentTypeError(f"invalid decimal {raw!r}") from exc
    if not d.is_finite() or d <= 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return d


def _cmd_paper_run(args: argparse.Namespace) -> int:
    settings = load_settings()
    if args.end <= args.start:
        print("--end must be after --start", file=sys.stderr)
        return 2
    with connect(settings.database_url) as conn:
        spec = registry.require_spec(conn, args.strategy, args.version)
        # Point-in-time: only data available at the end of the replay window is loaded; each
        # cycle then only sees bars closed before its simulated "now".
        data = load_strategy_data(conn, DatasetStore(settings.data_dir), spec, end=args.end)
    summary = paper_run(
        settings.database_url,
        spec,
        data,
        args.start,
        args.end,
        settings=settings,
        data_dir=settings.data_dir,
        capital=args.capital,
        latency_ms=args.latency_ms,
        label=args.label,
    )
    _print(summary.to_json())
    return 1 if summary.session.status == "halted" else 0


def _cmd_paper_step(args: argparse.Namespace) -> int:
    settings = load_settings()
    now = args.now or system_clock()
    with connect(settings.database_url) as conn:
        spec = registry.require_spec(conn, args.strategy, args.version)
        data = load_strategy_data(conn, DatasetStore(settings.data_dir), spec, end=now)
    summary = paper_step(
        settings.database_url,
        spec,
        data,
        now,
        settings=settings,
        data_dir=settings.data_dir,
        capital=args.capital,
        latency_ms=args.latency_ms,
        label=args.label,
    )
    out = summary.to_json()
    out["cycles_detail"] = [
        {
            "bar_close_time": c.bar_close_time,
            "outcome": c.outcome,
            "action": c.action,
            "reasons": c.reasons,
            "orders": c.orders,
        }
        for c in summary.cycles
    ]
    _print(out)
    return 1 if summary.session.status == "halted" else 0


def _cmd_sessions(_: argparse.Namespace) -> int:
    with connect(load_settings().database_url) as conn:
        rows = journal.list_sessions(conn)
    _print(
        [
            {
                "session_id": s.session_id,
                "strategy": f"{s.strategy_id}@{s.strategy_version}",
                "mode": s.mode,
                "kind": s.kind,
                "label": s.config.get("label"),
                "window": [s.window_start, s.window_end],
                "status": s.status,
                "halt_reason": s.halt_reason,
                "last_bar_close_time": s.last_bar_close_time,
            }
            for s in rows
        ]
    )
    return 0


def _session_or_fail(conn: Any, session_id: str) -> journal.Session | None:
    s = journal.get_session(conn, session_id)
    if s is None:
        print(f"no execution session {session_id}", file=sys.stderr)
    return s


def _cmd_positions(args: argparse.Namespace) -> int:
    with connect(load_settings().database_url) as conn:
        if _session_or_fail(conn, args.session) is None:
            return 1
        snap = journal.latest_position(conn, args.session)
    _print(None if snap is None else to_payload(snap))
    return 0


def _cmd_orders(args: argparse.Namespace) -> int:
    with connect(load_settings().database_url) as conn:
        if _session_or_fail(conn, args.session) is None:
            return 1
        rows = journal.session_orders(conn, args.session, open_only=args.open)
    _print(
        [
            {
                "order_id": o.order_id,
                "client_order_id": o.client_order_id,
                "purpose": o.purpose,
                "side": o.side,
                "type": o.order_type,
                "quantity": o.quantity,
                "stop_price": o.stop_price,
                "status": o.status,
                "filled_quantity": o.filled_quantity,
                "avg_fill_price": o.avg_fill_price,
                "reject_reason": o.reject_reason,
            }
            for o in rows
        ]
    )
    return 0


def _cmd_health(args: argparse.Namespace) -> int:
    settings = load_settings()
    with connect(settings.database_url) as conn:
        s = _session_or_fail(conn, args.session)
        if s is None:
            return 1
        start = args.start or s.window_start
        end = args.end or s.window_end or s.last_bar_close_time
        if start is None or end is None:
            print("session has no window; pass --start/--end", file=sys.stderr)
            return 2
        res = strategy_health_report(conn, s, start, end, settings.data_dir)
    _print(
        {
            "report": to_payload(res.report),
            "attribution": res.attribution,
            "expected_source": res.expected_source,
            "execution_quality": to_payload(res.quality),
            "feedback_tasks": [to_payload(t) for t in res.tasks],
        }
    )
    return 0


def _cmd_ks_status(_: argparse.Namespace) -> int:
    settings = load_settings()
    _print(kill_switch_status(settings.database_url, settings.data_dir).to_json())
    return 0


def _add_run_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--strategy", required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--capital", type=_decimal, default=Decimal(100_000))
    p.add_argument("--latency-ms", type=int, default=DEFAULT_LATENCY_MS)
    p.add_argument("--label", default="default", help="distinguishes otherwise equal sessions")


def register(subparsers: Any) -> None:
    ex = subparsers.add_parser("execution", help="Engine 07 paper execution, journal, health")
    sub = ex.add_subparsers(dest="execution_command", required=True)

    p = sub.add_parser("paper-run", help="replay historical bars through the paper workflow")
    _add_run_args(p)
    p.add_argument("--start", required=True, type=_utc)
    p.add_argument("--end", required=True, type=_utc)
    p.set_defaults(func=_cmd_paper_run)

    p = sub.add_parser("paper-step", help="process the latest closed bar once (cron-able)")
    _add_run_args(p)
    p.add_argument("--now", type=_utc, default=None, help="override the clock (UTC)")
    p.set_defaults(func=_cmd_paper_step)

    sub.add_parser("sessions", help="list execution sessions").set_defaults(func=_cmd_sessions)

    p = sub.add_parser("positions", help="latest position snapshot of a session")
    p.add_argument("--session", required=True)
    p.set_defaults(func=_cmd_positions)

    p = sub.add_parser("orders", help="orders of a session")
    p.add_argument("--session", required=True)
    p.add_argument("--open", action="store_true", help="open orders only")
    p.set_defaults(func=_cmd_orders)

    p = sub.add_parser("health-report", help="strategy health vs validated expectations")
    p.add_argument("--session", required=True)
    p.add_argument("--start", type=_utc, default=None)
    p.add_argument("--end", type=_utc, default=None)
    p.set_defaults(func=_cmd_health)

    sub.add_parser("kill-switch-status", help="kill switch state (fail closed)").set_defaults(
        func=_cmd_ks_status
    )

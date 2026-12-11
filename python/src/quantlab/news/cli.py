"""``quantlab news ...`` commands (Engine 02)."""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from typing import Any

from quantlab.common.config import load_settings
from quantlab.common.db import transaction
from quantlab.common.timeutils import parse_utc, system_clock, to_iso_z
from quantlab.contracts import to_payload
from quantlab.news import repository as repo
from quantlab.news import service
from quantlab.news.fetch import http_fetcher
from quantlab.news.pit import DEFAULT_STUDY_METRICS
from quantlab.news.sources import SOURCES

STATUSES = ("unverified", "corroborated", "verified_primary", "disputed", "retracted")


def _time(value: str | None) -> datetime | None:
    return None if value is None else parse_utc(value)


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, default=str, ensure_ascii=False))


def _cmd_sources(args: argparse.Namespace) -> int:
    with transaction(load_settings().database_url) as conn:
        repo.sync_sources(conn, SOURCES)
        rows = repo.list_sources(conn)
    for r in rows:
        state = "enabled " if r["enabled"] else "disabled"
        last = r["last_fetch_status"] or "-"
        print(
            f"{state} {r['kind']:<13} {r['source_type']:<16} {r['source_id']:<30} last={last}  {r['status_note'] or ''}"
        )
    return 0


def _cmd_collect(args: argparse.Namespace) -> int:
    with transaction(load_settings().database_url) as conn:
        res = service.collect(
            conn,
            http_fetcher(),
            source_ids=args.source or None,
            publish_settled=not args.no_publish,
        )
    for s in res.sources:
        print(
            f"{s.source_id:<22} {s.status:<6} items={s.items:<4} new={s.new:<4} dup={s.duplicates:<4} "
            f"revised={s.revised:<3} skipped={s.skipped} {s.error or ''}"
        )
    print(
        f"new articles={len(res.new_article_ids)} events created={res.events_created} "
        f"grouped into existing={res.articles_grouped} verifications={res.verifications_recorded} "
        f"settled events published={res.events_published}"
    )
    return 0 if any(s.status == "ok" for s in res.sources) else 1


def _cmd_calendar_sync(args: argparse.Namespace) -> int:
    with transaction(load_settings().database_url) as conn:
        res = service.calendar_sync(conn, http_fetcher(), source_ids=args.source or None)
    for s in res.sources:
        print(
            f"{s.source_id:<22} {s.status:<6} entries={s.items} new_versions={s.new} revisions={s.revised} {s.error or ''}"
        )
    print(
        f"versions created={res.versions_created} unchanged={res.unchanged} revisions={res.revisions}"
    )
    return 0 if any(s.status == "ok" for s in res.sources) else 1


def _cmd_list_events(args: argparse.Namespace) -> int:
    as_of = _time(args.as_of) or system_clock()
    with transaction(load_settings().database_url) as conn:
        events = service.events_as_of(
            conn, as_of, since=_time(args.since), limit=args.limit, category=args.category
        )
    if args.json:
        _print([to_payload(e) for e in events])
        return 0
    print(f"# events visible as of {to_iso_z(as_of)}: {len(events)}")
    for e in events:
        sched = "scheduled " if e.scheduled else "unexpected"
        pub = e.first_published_at.isoformat() if e.first_published_at else "unknown"
        print(
            f"{e.event_id}  {e.category:<20} {sched} {e.verification_status:<16} "
            f"n={len(e.articles):<2} published={pub}  {e.canonical_title[:90]}"
        )
    return 0


def _cmd_list_calendar(args: argparse.Namespace) -> int:
    as_of = _time(args.as_of) or system_clock()
    with transaction(load_settings().database_url) as conn:
        events = service.calendar_as_of(conn, as_of, _time(args.start), _time(args.end))
    for c in events:
        rel = c.release_time.isoformat() if c.release_time else "-"
        print(
            f"{c.event_id}  {c.scheduled_time.isoformat()}  {c.status:<9} release={rel}  {c.country}  {c.name}"
        )
    print(f"# {len(events)} calendar events known as of {to_iso_z(as_of)}")
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    now = system_clock()
    with transaction(load_settings().database_url) as conn:
        if args.event_id is None:
            n = service.reverify_all(conn, now)
            print(f"system verification re-run: {n} new verification records")
            return 0
        if args.status is None or not args.by:
            raise SystemExit("--status and --by (human reviewer id) are required for an override")
        model = service.record_human_verification(
            conn,
            event_id=args.event_id,
            status=args.status,
            reviewer_id=args.by,
            notes=args.notes,
            now=now,
            primary_source_url=args.primary_url,
        )
    _print(to_payload(model))
    return 0


def _cmd_event_study(args: argparse.Namespace) -> int:
    now = system_clock()
    metrics = [m.strip() for m in args.metrics.split(",") if m.strip()]
    with transaction(load_settings().database_url) as conn:
        req = service.create_event_study_request(
            conn,
            event_id=args.event_id,
            instrument=service.instrument_ref(args.symbol, args.market_type),
            timeframe=args.timeframe,
            pre_window_bars=args.pre,
            post_window_bars=args.post,
            metrics=metrics,
            baseline=args.baseline,
            as_of=_time(args.as_of),
            now=now,
        )
    _print(to_payload(req))
    return 0


def register(subparsers: Any) -> None:
    news = subparsers.add_parser("news", help="Engine 02: news & event intelligence")
    sub = news.add_subparsers(dest="news_command", required=True)

    sub.add_parser("sources", help="sync and list the source registry").set_defaults(
        func=_cmd_sources
    )

    p = sub.add_parser("collect", help="fetch feeds, store articles, group/classify/verify")
    p.add_argument("--source", action="append", help="source id (repeatable; default: all enabled)")
    p.add_argument("--no-publish", action="store_true", help="do not publish settled NewsEvents")
    p.set_defaults(func=_cmd_collect)

    p = sub.add_parser("calendar-sync", help="sync official economic calendars (point-in-time)")
    p.add_argument("--source", action="append", help="calendar source id (repeatable)")
    p.set_defaults(func=_cmd_calendar_sync)

    p = sub.add_parser("list-events", help="events as known at --as-of (point-in-time)")
    p.add_argument("--as-of", help="UTC ISO timestamp (default: now)")
    p.add_argument("--since", help="only events whose first availability is >= this time")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--category")
    p.add_argument("--json", action="store_true", help="print NewsEvent contract payloads")
    p.set_defaults(func=_cmd_list_events)

    p = sub.add_parser("list-calendar", help="calendar versions known at --as-of")
    p.add_argument("--as-of")
    p.add_argument("--start")
    p.add_argument("--end")
    p.set_defaults(func=_cmd_list_calendar)

    p = sub.add_parser(
        "verify", help="re-run deterministic verification, or record a human override"
    )
    p.add_argument("--event-id")
    p.add_argument("--status", choices=STATUSES)
    p.add_argument("--by", help="human reviewer id (required for an override)")
    p.add_argument("--notes")
    p.add_argument("--primary-url", help="URL of the original announcement (override)")
    p.set_defaults(func=_cmd_verify)

    p = sub.add_parser("event-study-request", help="create an EventStudyRequest for Engine 03")
    p.add_argument("--event-id", required=True, help="nev_... (news) or ece_... (calendar)")
    p.add_argument("--symbol", default="BTCUSDT")
    p.add_argument("--market-type", default="spot", choices=("spot", "usdm_perp"))
    p.add_argument("--timeframe", default="1h", choices=("1m", "5m", "15m", "1h", "4h", "1d"))
    p.add_argument("--pre", type=int, default=24, help="bars before the event")
    p.add_argument("--post", type=int, default=24, help="bars after the event")
    p.add_argument("--metrics", default=",".join(DEFAULT_STUDY_METRICS))
    p.add_argument(
        "--baseline",
        default="matched_random_times",
        choices=("unconditional", "matched_random_times", "same_hour_of_week"),
    )
    p.add_argument("--as-of", help="align using what was known at this time (default: now)")
    p.set_defaults(func=_cmd_event_study)

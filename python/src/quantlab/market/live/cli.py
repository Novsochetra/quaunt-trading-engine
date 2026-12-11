"""``quantlab market live-compact``: compact live-collector raw JSONL into Parquet datasets.

``register(subparsers)`` adds the ``live-compact`` sub-command to the *market* command's
sub-parsers (wired by the integrator into ``quantlab.market.cli``). For standalone use:
``python -m quantlab.market.live.cli live-compact --raw-dir data/live/raw --date 2026-12-11``.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from quantlab.common.config import load_settings
from quantlab.common.datasets import DatasetStore
from quantlab.common.db import transaction
from quantlab.common.log import configure_logging, get_logger, log_event
from quantlab.market.live.compaction import CompactionOptions, compact_day

log = get_logger(__name__)


def _cmd_live_compact(args: argparse.Namespace) -> int:
    settings = load_settings()
    raw_dir = Path(args.raw_dir).resolve()
    book_dir = Path(args.book_dir).resolve() if args.book_dir else raw_dir.parent / "book_snapshots"
    data_dir = Path(args.data_dir).resolve() if args.data_dir else settings.data_dir
    opts = CompactionOptions(
        raw_dir=raw_dir,
        book_dir=book_dir,
        date=args.date,
        symbol=args.symbol.upper(),
        market=args.market,
        include_open_hours=args.include_open_hours,
    )
    with transaction(settings.database_url) as conn:
        results = compact_day(conn, DatasetStore(data_dir), opts)
    summary: dict[str, Any] = {
        "date": args.date,
        "symbol": opts.symbol,
        "datasets": [r.summary() for r in results],
    }
    log_event(log, "live compaction finished", datasets=len(results))
    print(json.dumps(summary, indent=2, default=str))
    return 0


def register(subparsers: Any) -> None:
    p = subparsers.add_parser(
        "live-compact",
        help="compact live-collector raw JSONL (completed hours) into raw-layer Parquet + quality reports",
    )
    p.add_argument("--raw-dir", required=True, help="collector raw JSONL root (e.g. data/live/raw)")
    p.add_argument(
        "--book-dir", help="OrderBookSnapshot JSONL root (default: <raw-dir>/../book_snapshots)"
    )
    p.add_argument("--date", required=True, help="UTC date YYYY-MM-DD (receive-time partition)")
    p.add_argument("--symbol", default="BTCUSDT")
    p.add_argument("--market", default="spot", choices=["spot", "usdm_perp"])
    p.add_argument(
        "--data-dir", help="DatasetStore root (default: QUANTLAB_DATA_DIR or <repo>/data)"
    )
    p.add_argument(
        "--include-open-hours",
        action="store_true",
        help="also compact finalized files of hours that are not over yet (e.g. after a bounded run)",
    )
    p.set_defaults(func=_cmd_live_compact)


def main(argv: Sequence[str] | None = None) -> int:
    configure_logging(load_settings().log_level)
    parser = argparse.ArgumentParser(prog="quantlab-market-live")
    register(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args(argv)
    result: int = args.func(args)
    return result


if __name__ == "__main__":
    sys.exit(main())

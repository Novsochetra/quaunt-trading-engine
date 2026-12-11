"""``quantlab`` command-line entry point.

Engines register sub-commands via :data:`COMMAND_MODULES`: each module exposes
``register(subparsers)`` and sets ``func`` on its parsers.
"""

from __future__ import annotations

import argparse
import importlib
import sys
from collections.abc import Sequence

from quantlab.common.config import load_settings
from quantlab.common.db import migrate
from quantlab.common.log import configure_logging

# Engine CLI modules (added as engines are implemented). Missing modules are skipped.
COMMAND_MODULES: tuple[str, ...] = (
    "quantlab.market.cli",
    "quantlab.news.cli",
    "quantlab.research.cli",
    "quantlab.regime.cli",
    "quantlab.strategy.cli",
    "quantlab.validation.cli",
    "quantlab.risk.cli",
    "quantlab.execution.cli",
    "quantlab.ai.cli",
)


def _cmd_migrate(_: argparse.Namespace) -> int:
    applied = migrate(load_settings().database_url)
    print("applied:", ", ".join(applied) if applied else "nothing (up to date)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="quantlab", description="AI Quant Research & Trading Lab")
    sub = parser.add_subparsers(dest="command", required=True)
    db = sub.add_parser("db", help="database operations")
    db_sub = db.add_subparsers(dest="db_command", required=True)
    db_sub.add_parser("migrate", help="apply pending migrations").set_defaults(func=_cmd_migrate)
    for mod_name in COMMAND_MODULES:
        try:
            mod = importlib.import_module(mod_name)
        except ModuleNotFoundError as exc:
            if exc.name and mod_name.startswith(exc.name):
                continue
            raise
        mod.register(sub)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    settings = load_settings()
    configure_logging(settings.log_level)
    args = build_parser().parse_args(argv)
    result: int = args.func(args)
    return result


if __name__ == "__main__":
    sys.exit(main())

"""``quantlab strategy ...`` commands (Engine 05).

Exit codes: 0 success, 1 refused / failed run, 2 invalid input.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from quantlab.common.config import load_settings
from quantlab.common.datasets import DatasetStore
from quantlab.common.db import connect
from quantlab.common.timeutils import parse_utc, system_clock
from quantlab.contracts import ContractValidationError, to_payload
from quantlab.sim import CostModel
from quantlab.strategy import registry
from quantlab.strategy.base import ParamValue, PositionView
from quantlab.strategy.candidates import SelfApprovalError, create_candidate
from quantlab.strategy.data import load_strategy_data
from quantlab.strategy.features import register_strategy_features
from quantlab.strategy.report import render_report
from quantlab.strategy.runs import BacktestRunFailedError, build_request, execute
from quantlab.strategy.search import adopt_parameters, run_search
from quantlab.strategy.signals import latest_signal
from quantlab.strategy.spec import SpecValidationError, builtin_spec_paths, load_spec_file


def _value(raw: str) -> ParamValue:
    try:
        v = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    if isinstance(v, bool | int | float | str):
        return v
    raise argparse.ArgumentTypeError(f"unsupported value {raw!r}")


def _assignments(items: list[str] | None) -> dict[str, ParamValue]:
    out: dict[str, ParamValue] = {}
    for item in items or []:
        name, sep, raw = item.partition("=")
        if not sep:
            raise argparse.ArgumentTypeError(f"expected name=value, got {item!r}")
        out[name] = _value(raw)
    return out


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, sort_keys=True, default=str))


def _store() -> DatasetStore:
    return DatasetStore(load_settings().data_dir)


def _cmd_register(args: argparse.Namespace) -> int:
    if args.builtin:
        paths = [p for p in builtin_spec_paths() if args.builtin in ("all", p.stem)]
        if not paths:
            print(f"no built-in spec {args.builtin}", file=sys.stderr)
            return 2
    else:
        paths = [Path(args.spec)]
    try:
        specs = [load_spec_file(p) for p in paths]
        with connect(load_settings().database_url) as conn, conn.transaction():
            register_strategy_features(conn)
            for spec in specs:
                new = registry.register(conn, spec, args.actor)
                print(
                    f"{spec.strategy_id} {spec.version}: {'registered' if new else 'already registered (identical)'}"
                )
    except (SpecValidationError, ContractValidationError, ValueError) as exc:
        print(f"invalid spec: {exc}", file=sys.stderr)
        return 2
    except registry.ImmutableVersionError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    with connect(load_settings().database_url) as conn:
        rows = registry.list_versions(conn, args.strategy)
    for r in rows:
        status = f" [rejected x{r['rejections']}]" if r["rejections"] else ""
        print(
            f"{r['strategy_id']:<10} {r['version']:<8} {r['family']:<16} {r['name']}{status}"
            f"  parent={r['parent_version']} reason={r['change_reason']}"
        )
    return 0


def _costs(args: argparse.Namespace, base: dict[str, Any]) -> CostModel:
    d = dict(base)
    if args.costs:
        d.update(json.loads(Path(args.costs).read_text()))
    for key, attr in (
        ("taker_fee_bps", "taker_bps"),
        ("maker_fee_bps", "maker_bps"),
        ("slippage_bps", "slippage_bps"),
        ("slippage_model", "slippage_model"),
    ):
        if getattr(args, attr, None) is not None:
            d[key] = getattr(args, attr)
    if getattr(args, "no_funding", False):
        d["include_funding"] = False
    return CostModel.from_assumptions(d)


def _overrides(args: argparse.Namespace) -> list[dict[str, Any]]:
    return [
        {
            "name": k,
            "value": v,
            "rationale": args.override_rationale or "ad-hoc CLI override (exploration)",
            "research_ref": None,
        }
        for k, v in _assignments(args.set).items()
    ]


def _cmd_backtest(args: argparse.Namespace) -> int:
    settings = load_settings()
    store = DatasetStore(settings.data_dir)
    start, end = parse_utc(args.start), parse_utc(args.end) if args.end else system_clock()
    with connect(settings.database_url) as conn:
        try:
            spec = registry.require_spec(conn, args.strategy, args.version)
            data = load_strategy_data(conn, store, spec, end=end)
            req = build_request(
                spec,
                data,
                start,
                end,
                engine=args.engine,
                costs=_costs(args, spec.cost_assumptions.model_dump(mode="json")),
                initial_capital=args.capital,
                overrides=_overrides(args),
                random_seed=args.seed,
            )
            run = execute(conn, store, req, data=data, purpose=args.purpose, actor=args.actor)
            conn.commit()
        except BacktestRunFailedError as exc:
            conn.commit()  # keep the failed-run record
            print(str(exc), file=sys.stderr)
            return 1
        except (registry.UnknownStrategyError, SpecValidationError, ValueError) as exc:
            print(f"invalid request: {exc}", file=sys.stderr)
            return 2
    _print(
        {
            "run_id": run.run_id,
            "metrics": run.result.metrics,
            "diagnostics": run.result.diagnostics,
            "equity_ref": run.equity_ref,
            "trades_ref": run.trades_ref,
        }
    )
    return 0


def _cmd_param_search(args: argparse.Namespace) -> int:
    settings = load_settings()
    store = DatasetStore(settings.data_dir)
    space: dict[str, list[ParamValue]] = {}
    for item in args.param:
        name, _, values = item.partition("=")
        space[name] = [_value(v) for v in values.split(",") if v]
    start, end = parse_utc(args.start), parse_utc(args.end)
    with connect(settings.database_url) as conn:
        try:
            spec = registry.require_spec(conn, args.strategy, args.version)
            summary = run_search(
                conn,
                store,
                spec,
                space,
                start,
                end,
                method=args.method,
                n_trials=args.trials,
                seed=args.seed,
                engine=args.engine,
                initial_capital=args.capital,
                objective=args.objective,
                actor=args.actor,
            )
            conn.commit()
        except (registry.UnknownStrategyError, SpecValidationError, ValueError) as exc:
            print(f"invalid search: {exc}", file=sys.stderr)
            return 2
    _print(
        {
            "search_id": summary.search_id,
            "trials_recorded": len(summary.trials),
            "failed": sum(t.status == "failed" for t in summary.trials),
            "parameter_sets_evaluated_for_strategy": summary.total_trials_for_strategy,
            "ranked_informational_only": [
                {"params": t.params, summary.objective: t.objective_value, "run_id": t.run_id}
                for t in summary.ranked()[:10]
            ],
            "note": "nothing was adopted; use `quantlab strategy adopt-params` with a change reason",
        }
    )
    return 0


def _cmd_adopt(args: argparse.Namespace) -> int:
    with connect(load_settings().database_url) as conn:
        try:
            spec = adopt_parameters(
                conn,
                args.strategy,
                args.from_version,
                args.to_version,
                _assignments(args.set),
                args.reason,
                args.actor,
                args.search_id,
            )
            conn.commit()
        except (SpecValidationError, ValueError, registry.UnknownStrategyError) as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
    print(f"registered {spec.strategy_id} {spec.version} (parent {args.from_version})")
    return 0


def _cmd_derive(args: argparse.Namespace) -> int:
    changes = {k: (v, args.rationale, args.research_ref) for k, v in _assignments(args.set).items()}
    with connect(load_settings().database_url) as conn:
        try:
            spec = registry.derive_version(
                conn,
                args.strategy,
                args.from_version,
                args.to_version,
                args.reason,
                args.actor,
                parameter_changes=changes,
            )
            conn.commit()
        except (
            SpecValidationError,
            ValueError,
            registry.UnknownStrategyError,
            registry.ImmutableVersionError,
        ) as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
    print(f"registered {spec.strategy_id} {spec.version} (parent {args.from_version})")
    return 0


def _cmd_reject(args: argparse.Namespace) -> int:
    with connect(load_settings().database_url) as conn:
        try:
            registry.reject_version(
                conn,
                args.strategy,
                args.version,
                args.reason,
                args.actor,
                {"run_ids": args.runs.split(",") if args.runs else []},
            )
            conn.commit()
        except (ValueError, registry.UnknownStrategyError) as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
    print(f"rejection of {args.strategy} {args.version} recorded (version preserved)")
    return 0


def _cmd_candidate(args: argparse.Namespace) -> int:
    with connect(load_settings().database_url) as conn:
        try:
            cand = create_candidate(
                conn,
                args.strategy,
                args.version,
                args.runs.split(","),
                requested_stage=args.stage,
                notes=args.notes,
                actor=args.actor,
            )
            conn.commit()
        except SelfApprovalError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        except (ValueError, registry.UnknownStrategyError) as exc:
            print(f"invalid candidate: {exc}", file=sys.stderr)
            return 2
    _print(to_payload(cand))
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    with connect(load_settings().database_url) as conn:
        text = render_report(
            conn,
            run_ids=args.runs.split(",") if args.runs else None,
            strategy_id=args.strategy,
            title=args.title,
        )
    if args.out:
        Path(args.out).write_text(text + "\n")
        print(f"wrote {args.out}")
    else:
        print(text)
    return 0


def _cmd_signal(args: argparse.Namespace) -> int:
    settings = load_settings()
    store = DatasetStore(settings.data_dir)
    as_of = parse_utc(args.as_of) if args.as_of else system_clock()
    with connect(settings.database_url) as conn:
        spec = registry.require_spec(conn, args.strategy, args.version)
        data = load_strategy_data(conn, store, spec, end=as_of)
    sig = latest_signal(spec, data, PositionView(), as_of, mode="paper")
    _print(to_payload(sig))
    return 0


def _cmd_features(_: argparse.Namespace) -> int:
    with connect(load_settings().database_url) as conn, conn.transaction():
        added = register_strategy_features(conn)
    print("registered:", ", ".join(added) if added else "nothing new")
    return 0


def register(subparsers: Any) -> None:
    root = subparsers.add_parser("strategy", help="Engine 05 - strategy research")
    sub = root.add_subparsers(dest="strategy_command", required=True)
    actor = {"default": "human:cli", "help": "human:<id> | system:<id> | ai:<id>"}

    p = sub.add_parser("register", help="register a strategy specification version")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--spec", help="spec JSON file")
    g.add_argument("--builtin", help="built-in spec id (e.g. BTC-001) or 'all'")
    p.add_argument("--actor", **actor)
    p.set_defaults(func=_cmd_register)

    p = sub.add_parser("list", help="list strategy versions")
    p.add_argument("--strategy")
    p.set_defaults(func=_cmd_list)

    def cost_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--costs", help="CostAssumptions JSON file (overrides the spec's)")
        p.add_argument("--taker-bps", type=float)
        p.add_argument("--maker-bps", type=float)
        p.add_argument("--slippage-bps", type=float)
        p.add_argument(
            "--slippage-model", choices=["fixed_bps", "volatility_scaled", "spread_plus_impact"]
        )
        p.add_argument("--no-funding", action="store_true")

    p = sub.add_parser("backtest", help="run and store a backtest")
    p.add_argument("--strategy", required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--start", required=True)
    p.add_argument("--end")
    p.add_argument("--engine", choices=["event_driven", "vectorized"], default="event_driven")
    p.add_argument("--capital", type=float, default=100_000.0)
    p.add_argument("--set", action="append", help="parameter override name=value (recorded)")
    p.add_argument("--override-rationale")
    p.add_argument("--seed", type=int)
    p.add_argument(
        "--purpose", choices=["exploration", "validation", "report"], default="exploration"
    )
    p.add_argument("--actor", **actor)
    cost_args(p)
    p.set_defaults(func=_cmd_backtest)

    p = sub.add_parser("param-search", help="grid / random parameter search (every trial recorded)")
    p.add_argument("--strategy", required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--param", action="append", required=True, help="name=v1,v2,...")
    p.add_argument("--method", choices=["grid", "random"], default="grid")
    p.add_argument("--trials", type=int)
    p.add_argument("--seed", type=int)
    p.add_argument("--start", required=True)
    p.add_argument("--end", required=True)
    p.add_argument("--engine", choices=["event_driven", "vectorized"], default="vectorized")
    p.add_argument("--capital", type=float, default=100_000.0)
    p.add_argument("--objective", default="sharpe")
    p.add_argument("--actor", **actor)
    p.set_defaults(func=_cmd_param_search)

    p = sub.add_parser("adopt-params", help="explicitly create a new version from search results")
    p.add_argument("--strategy", required=True)
    p.add_argument("--search-id", required=True)
    p.add_argument("--from", dest="from_version", required=True)
    p.add_argument("--to", dest="to_version", required=True)
    p.add_argument("--set", action="append", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--actor", **actor)
    p.set_defaults(func=_cmd_adopt)

    p = sub.add_parser("derive", help="create a new version with changed parameters")
    p.add_argument("--strategy", required=True)
    p.add_argument("--from", dest="from_version", required=True)
    p.add_argument("--to", dest="to_version", required=True)
    p.add_argument("--set", action="append", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--rationale", required=True, help="rationale for the changed parameters")
    p.add_argument("--research-ref")
    p.add_argument("--actor", **actor)
    p.set_defaults(func=_cmd_derive)

    p = sub.add_parser("reject", help="record a research rejection (version is preserved)")
    p.add_argument("--strategy", required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--runs", help="comma-separated evidence run ids")
    p.add_argument("--actor", **actor)
    p.set_defaults(func=_cmd_reject)

    p = sub.add_parser("candidate", help="propose a StrategyCandidate to Engine 06")
    p.add_argument("--strategy", required=True)
    p.add_argument("--version", required=True)
    p.add_argument(
        "--runs", required=True, help="comma-separated backtest run ids (first = primary)"
    )
    p.add_argument("--stage", default="exploratory_backtest")
    p.add_argument("--notes")
    p.add_argument("--actor", **actor)
    p.set_defaults(func=_cmd_candidate)

    p = sub.add_parser("report", help="markdown report from stored runs")
    p.add_argument("--strategy")
    p.add_argument("--runs", help="comma-separated run ids")
    p.add_argument("--title", default="Strategy research report")
    p.add_argument("--out")
    p.set_defaults(func=_cmd_report)

    p = sub.add_parser(
        "signal", help="latest-closed-bar signal for a flat position (paper preview)"
    )
    p.add_argument("--strategy", required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--as-of")
    p.set_defaults(func=_cmd_signal)

    p = sub.add_parser("register-features", help="register strat_* FeatureDefinitions")
    p.set_defaults(func=_cmd_features)

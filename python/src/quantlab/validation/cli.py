"""``quantlab validation ...`` commands (Engine 06, validation half).

Exit codes: 0 success (``run``: decision ``pass``), 1 refused / gates not passed / run failed,
2 invalid input. The CLI cannot authenticate its user: the declared ``--actor`` is recorded.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from typing import Any

from quantlab.common.config import load_settings
from quantlab.common.datasets import DatasetStore
from quantlab.common.db import connect
from quantlab.common.timeutils import parse_utc, system_clock
from quantlab.contracts import ContractValidationError, to_payload
from quantlab.contracts.generated.common_schema import Actor
from quantlab.strategy.data import load_strategy_data
from quantlab.strategy.registry import UnknownStrategyError, require_spec
from quantlab.validation import lifecycle, paper
from quantlab.validation.policy import DEFAULT_POLICY, REPORT_STAGES
from quantlab.validation.runner import make_request
from quantlab.validation.store import (
    ValidationRunError,
    declared_split,
    get_report,
    list_runs,
    parse_actor,
    report_metrics,
    run_validation,
)
from quantlab.validation.walkforward import WalkForwardConfig


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, sort_keys=True, default=str))


def _policy_ref(raw: str | None) -> tuple[str, int | None] | None:
    if not raw:
        return None
    pid, _, ver = raw.partition("@")
    return pid, int(ver) if ver else None


def _actor(raw: str) -> Actor:
    return parse_actor(raw)


def _windows(
    args: argparse.Namespace,
    declared: tuple[tuple[datetime, datetime], tuple[datetime, datetime]] | None,
) -> tuple[tuple[datetime, datetime], tuple[datetime, datetime]]:
    given = [args.is_start, args.is_end, args.oos_start, args.oos_end]
    if all(v is None for v in given):
        if declared is None:
            raise ValueError(
                "no split declared yet: pass --is-start/--is-end/--oos-start/--oos-end"
            )
        return declared
    if any(v is None for v in given):
        raise ValueError("pass all four of --is-start --is-end --oos-start --oos-end")
    return (parse_utc(args.is_start), parse_utc(args.is_end)), (
        parse_utc(args.oos_start),
        parse_utc(args.oos_end),
    )


def _cmd_run(args: argparse.Namespace) -> int:
    settings = load_settings()
    store = DatasetStore(settings.data_dir)
    try:
        actor = _actor(args.actor)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    with connect(settings.database_url) as conn:
        try:
            spec = require_spec(conn, args.strategy, args.version)
            is_w, oos_w = _windows(args, declared_split(conn, args.strategy, args.version))
            use_oos = REPORT_STAGES.index(args.stage) >= REPORT_STAGES.index(
                "out_of_sample_validation"
            )
            data = load_strategy_data(conn, store, spec, end=oos_w[1] if use_oos else is_w[1])
            wf = None
            if args.wf_train_bars:
                wf = WalkForwardConfig(
                    args.wf_train_bars,
                    args.wf_test_bars,
                    args.wf_step_bars or args.wf_test_bars,
                    args.wf_embargo_bars,
                    args.wf_anchored,
                )
            req = make_request(
                spec,
                data.dataset_refs,
                args.stage,
                is_w,
                oos_w,
                walk_forward=wf,
                cost_stress_multipliers=[float(x) for x in args.stress.split(",") if x],
                requested_by={"type": actor.type, "id": actor.id},
                random_seed=args.seed,
                candidate_id=args.candidate,
            )
        except (UnknownStrategyError, ValueError, ContractValidationError) as exc:
            print(f"invalid request: {exc}", file=sys.stderr)
            return 2
        try:
            outcome = run_validation(conn, store, req, actor=actor)
            transition = None
            if args.apply:
                transition = lifecycle.apply_report(
                    conn,
                    outcome.report.report_id,
                    actor=actor,
                    risk_policy=_policy_ref(args.risk_policy),
                )
            conn.commit()
        except ValidationRunError as exc:
            conn.commit()  # keep the failed-run record
            print(str(exc), file=sys.stderr)
            return 1
        except lifecycle.LifecycleError as exc:
            conn.commit()  # the report is kept; only the transition was refused
            print(f"report stored; transition refused: {exc}", file=sys.stderr)
            return 1
    rep = outcome.report
    _print(
        {
            "report_id": rep.report_id,
            "strategy": f"{rep.strategy.strategy_id}@{rep.strategy.strategy_version}",
            "target_stage": rep.target_stage,
            "decision": rep.decision,
            "failed_gates": [
                {
                    "gate": g.gate,
                    "value": g.value,
                    "comparator": g.comparator,
                    "threshold": g.threshold,
                }
                for g in rep.gates
                if not g.passed
            ],
            "transition": None
            if transition is None
            else {
                "stage_to": transition.approval.stage_to,
                "decision": transition.approval.decision,
                "permission_id": None
                if transition.permission is None
                else transition.permission.permission_id,
            },
        }
    )
    return 0 if rep.decision == "pass" else 1


def _cmd_report(args: argparse.Namespace) -> int:
    with connect(load_settings().database_url) as conn:
        rep = get_report(conn, args.id)
        metrics = report_metrics(conn, args.id) if args.metrics else None
    if rep is None:
        print(f"report {args.id} not found", file=sys.stderr)
        return 2
    if args.json:
        _print(to_payload(rep) | ({"metrics": metrics} if metrics is not None else {}))
        return 0
    print(
        f"{rep.report_id}  {rep.strategy.strategy_id}@{rep.strategy.strategy_version}  "
        f"stage={rep.target_stage}  decision={rep.decision.upper()}"
    )
    print("gates:")
    for g in rep.gates:
        val = "n/a" if g.value is None else f"{g.value:.4g}"
        print(
            f"  [{'PASS' if g.passed else 'FAIL'}] {g.gate:<32} {val:>10} {g.comparator} {g.threshold}"
        )
    print("leakage checks:")
    for c in rep.leakage_checks:
        print(f"  [{'ok' if c.passed else '!!'}] {c.gate:<40} {c.details or ''}"[:160])
    if metrics:
        print("metrics:")
        for k, v in metrics.items():
            print(f"  {k:<48} {v}")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    with connect(load_settings().database_url) as conn:
        rows = list_runs(conn, args.strategy, args.version)
    for r in rows:
        print(
            f"{r['report_id']}  {r['strategy_id']}@{r['version']:<8} {r['target_stage']:<26} "
            f"{r['status']:<9} {r['decision'] or '-':<20} {r['created_at']:%Y-%m-%d %H:%M}"
        )
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    with connect(load_settings().database_url) as conn:
        state = lifecycle.current_stage(conn, args.strategy, args.version)
        hist = lifecycle.history(conn, args.strategy, args.version)
        perms = lifecycle.list_permissions(conn, args.strategy, args.version)
    _print(
        {
            "strategy": f"{args.strategy}@{args.version}",
            "stage": state.stage,
            "paused_from": state.paused_from,
            "history": [
                {
                    "approval_id": a.approval_id,
                    "from": a.stage_from,
                    "to": a.stage_to,
                    "decision": a.decision,
                    "approver": f"{a.approver.type}:{a.approver.id}",
                    "report": a.validation_report_id,
                    "reason": a.reason,
                    "decided_at": a.decided_at,
                }
                for a in hist
            ],
            "permissions": [
                {"permission_id": p.permission_id, "mode": p.mode, "revoked": p.revoked}
                for p in perms
            ],
        }
    )
    return 0


def _transition(fn: Any, args: argparse.Namespace, **kw: Any) -> int:
    try:
        actor = _actor(args.actor)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    with connect(load_settings().database_url) as conn:
        try:
            t = fn(conn, args.strategy, args.version, actor=actor, reason=args.reason, **kw)
            conn.commit()
        except lifecycle.LifecycleError as exc:
            conn.commit()  # refusals write nothing except a (failed) paper-evidence assessment
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        except ContractValidationError as exc:
            conn.rollback()
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        except UnknownStrategyError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    _print(
        {
            "approval_id": t.approval.approval_id,
            "stage_from": t.approval.stage_from,
            "stage_to": t.approval.stage_to,
            "decision": t.approval.decision,
            "permission": None if t.permission is None else to_payload(t.permission),
            "revoked_permissions": list(t.revoked),
        }
    )
    return 0


def _approve(
    conn: Any, strategy: str, version: str, *, actor: Actor, reason: str, **kw: Any
) -> Any:
    return lifecycle.approve(conn, strategy, version, kw.pop("to"), actor, reason, **kw)


def _cmd_approve(args: argparse.Namespace) -> int:
    return _transition(
        _approve,
        args,
        to=args.to,
        report_id=args.report_id,
        risk_policy=_policy_ref(args.risk_policy),
    )


def _simple(fn: Any) -> Any:
    def call(
        conn: Any, strategy: str, version: str, *, actor: Actor, reason: str, **kw: Any
    ) -> Any:
        return fn(conn, strategy, version, actor, reason, **kw)

    return call


def _cmd_apply(args: argparse.Namespace) -> int:
    try:
        actor = _actor(args.actor)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    with connect(load_settings().database_url) as conn:
        try:
            t = lifecycle.apply_report(
                conn, args.report_id, actor=actor, risk_policy=_policy_ref(args.risk_policy)
            )
            conn.commit()
        except (lifecycle.LifecycleError, ContractValidationError) as exc:
            conn.rollback()
            print(f"refused: {exc}", file=sys.stderr)
            return 1
    _print(
        {
            "stage_to": t.approval.stage_to,
            "decision": t.approval.decision,
            "approval_id": t.approval.approval_id,
            "permission_id": None if t.permission is None else t.permission.permission_id,
        }
    )
    return 0


def _cmd_permissions(args: argparse.Namespace) -> int:
    with connect(load_settings().database_url) as conn:
        perms = lifecycle.list_permissions(
            conn, args.strategy, args.version, active_only=args.active, now=system_clock()
        )
    _print([to_payload(p) for p in perms])
    return 0


def _cmd_paper_evidence(args: argparse.Namespace) -> int:
    with connect(load_settings().database_url) as conn:
        try:
            since = lifecycle.paper_since(conn, args.strategy, args.version)
        except lifecycle.LifecycleError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        ev = paper.collect_paper_evidence(conn, args.strategy, args.version, since)
    a = paper.assess_paper_evidence(ev, DEFAULT_POLICY.paper)
    _print(
        {
            "passed": a.passed,
            "period": [a.period_start, a.period_end],
            "gates": [g.payload() for g in a.gates],
            "evidence": a.evidence_refs,
        }
    )
    return 0 if a.passed else 1


def _strategy_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--strategy", required=True)
    p.add_argument("--version", required=True)


def _decision_args(p: argparse.ArgumentParser) -> None:
    _strategy_args(p)
    p.add_argument("--actor", required=True, help="human:<name> | system:<id> | ai:<id>")
    p.add_argument("--reason", required=True)


def register(subparsers: Any) -> None:
    root = subparsers.add_parser("validation", help="Engine 06 - strategy validation & approval")
    sub = root.add_subparsers(dest="validation_command", required=True)

    p = sub.add_parser("run", help="independently validate a strategy version for a stage")
    _strategy_args(p)
    p.add_argument("--stage", required=True, choices=REPORT_STAGES)
    for name in ("--is-start", "--is-end", "--oos-start", "--oos-end"):
        p.add_argument(name, help="UTC ISO time; omit all four to reuse the declared split")
    p.add_argument("--wf-train-bars", type=int)
    p.add_argument("--wf-test-bars", type=int)
    p.add_argument("--wf-step-bars", type=int)
    p.add_argument("--wf-embargo-bars", type=int, default=0)
    p.add_argument("--wf-anchored", action="store_true")
    p.add_argument("--stress", default="1.5,2,3", help="cost stress multipliers (2 always added)")
    p.add_argument("--seed", type=int, default=1729)
    p.add_argument("--candidate", help="StrategyCandidate id (parameter-trial disclosure)")
    p.add_argument("--actor", default="system:engine06.validation")
    p.add_argument(
        "--apply", action="store_true", help="act on the decision (approve/reject/return)"
    )
    p.add_argument("--risk-policy", help="policy_id[@version] for the paper permission")
    p.set_defaults(func=_cmd_run)

    p = sub.add_parser("report", help="show a validation report")
    p.add_argument("--id", required=True)
    p.add_argument("--json", action="store_true")
    p.add_argument("--metrics", action="store_true")
    p.set_defaults(func=_cmd_report)

    p = sub.add_parser("list", help="list validation runs")
    p.add_argument("--strategy")
    p.add_argument("--version")
    p.set_defaults(func=_cmd_list)

    p = sub.add_parser("status", help="current stage, approval history and permissions")
    _strategy_args(p)
    p.set_defaults(func=_cmd_status)

    p = sub.add_parser("approve", help="approve the next stage (human for human_approval / live)")
    _decision_args(p)
    p.add_argument("--to", required=True)
    p.add_argument("--report-id")
    p.add_argument("--risk-policy", help="policy_id[@version] (paper_trading / live eligibility)")
    p.set_defaults(func=_cmd_approve)

    p = sub.add_parser("apply", help="act on a stored report (system or human actor)")
    p.add_argument("--report-id", required=True)
    p.add_argument("--actor", default="system:engine06.validation")
    p.add_argument("--risk-policy")
    p.set_defaults(func=_cmd_apply)

    for name, fn, help_ in (
        ("pause", lifecycle.pause, "pause (revokes permissions; any actor)"),
        ("retire", lifecycle.retire, "retire (terminal; revokes permissions)"),
        ("reject", lifecycle.reject, "reject (terminal; revokes permissions)"),
        (
            "return",
            lifecycle.return_for_research,
            "return for research (back to research_candidate)",
        ),
    ):
        p = sub.add_parser(name, help=help_)
        _decision_args(p)
        p.set_defaults(func=lambda a, f=fn: _transition(_simple(f), a))

    p = sub.add_parser("resume", help="resume a paused strategy (human)")
    _decision_args(p)
    p.add_argument("--risk-policy")
    p.set_defaults(
        func=lambda a: _transition(
            _simple(lifecycle.resume), a, risk_policy=_policy_ref(a.risk_policy)
        )
    )

    p = sub.add_parser("permissions", help="list trading permissions")
    p.add_argument("--strategy")
    p.add_argument("--version")
    p.add_argument("--active", action="store_true")
    p.set_defaults(func=_cmd_permissions)

    p = sub.add_parser("paper-evidence", help="assess Engine 07 paper-trading evidence (read only)")
    _strategy_args(p)
    p.set_defaults(func=_cmd_paper_evidence)

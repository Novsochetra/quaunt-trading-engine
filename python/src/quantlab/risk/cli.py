"""``quantlab risk ...`` commands (also runnable as ``python -m quantlab.risk.cli ...``).

Actors are given as ``type:id`` (``human:alice``). The CLI cannot authenticate who runs it: the
declared actor is recorded in the audit log, and non-human actors are refused where required.

Exit codes: 0 success / approve, 1 reject (``evaluate``) or refused action, 2 invalid input.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from quantlab.common.config import load_settings
from quantlab.common.db import connect
from quantlab.contracts import ContractValidationError, from_payload, to_payload
from quantlab.contracts.generated.common_schema import Actor
from quantlab.contracts.generated.execution_request_schema import ExecutionRequest
from quantlab.risk.context import ContextValidationError, RiskContext
from quantlab.risk.guard import evaluate
from quantlab.risk.killswitch import (
    KillSwitchError,
    disengage,
    engage_failsafe,
    kill_switch_status,
)
from quantlab.risk.policy import PolicyValidationError, RiskPolicy
from quantlab.risk.store import ActorNotAllowedError, create_policy, get_policy, record_assessment


def _actor(raw: str) -> Actor:
    kind, sep, ident = raw.partition(":")
    if not sep or kind not in {"human", "system", "ai"} or not ident:
        raise argparse.ArgumentTypeError("actor must be 'human:<id>', 'system:<id>' or 'ai:<id>'")
    return Actor.model_validate({"type": kind, "id": ident})


def _read_json(path: str) -> Any:
    return json.loads(Path(path).read_text())


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, sort_keys=True, default=str))


def _cmd_policy_create(args: argparse.Namespace) -> int:
    doc = _read_json(args.file)
    if not isinstance(doc, dict) or set(doc) != {"policy_id", "limits"}:
        print("policy file must be {'policy_id': ..., 'limits': {...}}", file=sys.stderr)
        return 2
    try:
        with connect(load_settings().database_url) as conn, conn.transaction():
            policy = create_policy(conn, str(doc["policy_id"]), doc["limits"], args.actor)
    except ActorNotAllowedError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    except PolicyValidationError as exc:
        print(f"invalid policy: {exc}", file=sys.stderr)
        return 2
    _print(policy.to_json())
    return 0


def _cmd_policy_show(args: argparse.Namespace) -> int:
    with connect(load_settings().database_url) as conn:
        policy = get_policy(conn, args.policy_id, args.version)
    if policy is None:
        print("policy not found", file=sys.stderr)
        return 1
    _print(policy.to_json())
    return 0


def _cmd_ks_status(_: argparse.Namespace) -> int:
    settings = load_settings()
    _print(kill_switch_status(settings.database_url, settings.data_dir).to_json())
    return 0


def _cmd_ks_engage(args: argparse.Namespace) -> int:
    settings = load_settings()
    try:
        where = engage_failsafe(settings.database_url, settings.data_dir, args.actor, args.reason)
    except KillSwitchError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    _print({"engaged": True, "recorded_in": where})
    return 0


def _cmd_ks_disengage(args: argparse.Namespace) -> int:
    settings = load_settings()
    try:
        with connect(settings.database_url) as conn, conn.transaction():
            disengage(conn, args.actor, args.reason)
    except KillSwitchError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    state = kill_switch_status(settings.database_url, settings.data_dir)
    if state.file_present:
        print(
            f"note: override file {settings.data_dir / 'KILL_SWITCH'} still present - "
            "kill switch stays engaged until a human removes it",
            file=sys.stderr,
        )
    _print(state.to_json())
    return 0


def _cmd_evaluate(args: argparse.Namespace) -> int:
    settings = load_settings()
    try:
        request = from_payload(ExecutionRequest, _read_json(args.request_file))
        context = RiskContext.from_json(_read_json(args.context_file))
        policy: RiskPolicy | None
        if args.policy_file:
            policy = RiskPolicy.from_json(_read_json(args.policy_file))
        else:
            if context.permission is None:
                print("no --policy-file and no permission in context", file=sys.stderr)
                return 2
            with connect(settings.database_url) as conn:
                policy = get_policy(
                    conn,
                    context.permission.risk_policy_id,
                    context.permission.risk_policy_version,
                )
            if policy is None:
                print("policy named by the permission not found", file=sys.stderr)
                return 2
    except (
        OSError,
        ValueError,
        ContractValidationError,
        ContextValidationError,
        PolicyValidationError,
    ) as exc:
        print(f"invalid input: {exc}", file=sys.stderr)
        return 2
    assessment = evaluate(request, context, policy, settings=settings)
    if args.record:
        with connect(settings.database_url) as conn, conn.transaction():
            record_assessment(conn, assessment)
    _print(to_payload(assessment))
    return 0 if assessment.decision == "approve" else 1


def register(subparsers: Any) -> None:
    risk = subparsers.add_parser(
        "risk", help="Engine 06 risk policies, kill switch, pre-trade guard"
    )
    sub = risk.add_subparsers(dest="risk_command", required=True)

    p = sub.add_parser("policy-create", help="create a new risk policy version (human only)")
    p.add_argument("--file", required=True, help="JSON {policy_id, limits}")
    p.add_argument("--actor", required=True, type=_actor, help="human:<id>")
    p.set_defaults(func=_cmd_policy_create)

    p = sub.add_parser("policy-show", help="show a risk policy version (default: latest)")
    p.add_argument("--policy-id", required=True)
    p.add_argument("--version", type=int, default=None)
    p.set_defaults(func=_cmd_policy_show)

    ks = sub.add_parser("kill-switch", help="emergency stop")
    ks_sub = ks.add_subparsers(dest="ks_command", required=True)
    p = ks_sub.add_parser("engage", help="engage (DB; falls back to the override file)")
    p.add_argument("--reason", required=True)
    p.add_argument("--actor", required=True, type=_actor)
    p.set_defaults(func=_cmd_ks_engage)
    p = ks_sub.add_parser("disengage", help="disengage (human actor + reason required)")
    p.add_argument("--reason", required=True)
    p.add_argument("--actor", required=True, type=_actor)
    p.set_defaults(func=_cmd_ks_disengage)
    ks_sub.add_parser("status", help="current state (file + DB, fail closed)").set_defaults(
        func=_cmd_ks_status
    )

    p = sub.add_parser("evaluate", help="offline pre-trade evaluation of one request")
    p.add_argument("--request-file", required=True, help="ExecutionRequest JSON")
    p.add_argument("--context-file", required=True, help="RiskContext JSON")
    p.add_argument("--policy-file", default=None, help="policy JSON (default: load from DB)")
    p.add_argument("--record", action="store_true", help="persist the assessment")
    p.set_defaults(func=_cmd_evaluate)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="quantlab")
    register(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args(argv)
    result: int = args.func(args)
    return result


if __name__ == "__main__":
    sys.exit(main())

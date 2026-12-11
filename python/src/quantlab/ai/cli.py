"""``quantlab ai ...`` commands: review, brief, list, prompts."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from typing import Any

from quantlab.ai.inputs import load_brief_inputs
from quantlab.ai.prompts import PromptRegistry
from quantlab.ai.providers import (
    AnthropicProvider,
    FakeProvider,
    LLMProvider,
    LLMRequest,
    ProviderError,
)
from quantlab.ai.store import (
    OutputNotFoundError,
    ReviewPermissionError,
    ReviewTransitionError,
    list_outputs,
    review_output,
)
from quantlab.ai.workflows import AIRunner, dry_run_report_output, market_report
from quantlab.common.config import load_settings
from quantlab.common.db import transaction
from quantlab.contracts.generated.common_schema import Actor


def _cmd_review(args: argparse.Namespace) -> int:
    settings = load_settings()
    try:
        with transaction(settings.database_url) as conn:
            record = review_output(
                conn,
                args.output_id,
                actor=Actor(type="human", id=args.reviewer),
                status=args.status,
                notes=args.notes,
            )
    except OutputNotFoundError:
        print(f"error: AI output {args.output_id} not found", file=sys.stderr)
        return 1
    except (ReviewPermissionError, ReviewTransitionError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"{record.output_id}: status={record.status} reviewed_by={record.reviewed_by}")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    settings = load_settings()
    with transaction(settings.database_url) as conn:
        records = list_outputs(conn, status=args.status, task_type=args.task_type, limit=args.limit)
    for r in records:
        guard = r.output.get("guardrails", {})
        print(
            f"{r.output_id}\t{r.status}\t{r.task_type}\t{r.prompt_id}@{r.prompt_version}\t"
            f"{r.provider}:{r.model}\t{r.created_at.isoformat()}\t"
            f"guardrails={'pass' if guard.get('passed') else 'fail'}"
        )
    if not records:
        print("no AI outputs")
    return 0


def _cmd_brief(args: argparse.Namespace) -> int:
    settings = load_settings()
    day = date.fromisoformat(args.date)
    with transaction(settings.database_url) as conn:
        inputs = load_brief_inputs(conn, day)
        provider: LLMProvider
        if args.provider == "fake":

            def responder(_: LLMRequest) -> dict[str, Any]:
                return dry_run_report_output(inputs)

            provider = FakeProvider(responder=responder, model="template-dry-run")
        else:
            try:
                provider = AnthropicProvider.from_settings(settings)
            except ProviderError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
        runner = AIRunner(provider=provider, conn=None if args.no_persist else conn)
        try:
            result = market_report(runner, inputs)
        except ProviderError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    if result.passed:
        print(result.artifacts["report.md"])
    else:
        print(json.dumps(result.guardrails.to_dict(), indent=2), file=sys.stderr)
    persisted = "not persisted" if args.no_persist else "persisted"
    print(
        f"AI output {result.record.output_id}: status={result.record.status} ({persisted})",
        file=sys.stderr,
    )
    return 0 if result.passed else 1


def _cmd_prompts(args: argparse.Namespace) -> int:
    registry = PromptRegistry()
    if args.lock:
        added = registry.lock_new_versions()
        print("published:", ", ".join(added) if added else "nothing new")
    for t in registry.templates():
        state = "published" if t.published else "UNPUBLISHED"
        print(f"{t.key}\t{t.task_type}\t{state}\t{t.content_sha256[:16]}\t{t.description}")
    return 0


def register(subparsers: Any) -> None:
    ai = subparsers.add_parser("ai", help="AI assistance layer (drafts for human review)")
    sub = ai.add_subparsers(dest="ai_command", required=True)

    review = sub.add_parser("review", help="human review of an AI output")
    review.add_argument("--output-id", required=True)
    review.add_argument("--status", required=True, choices=["reviewed", "accepted", "rejected"])
    review.add_argument("--reviewer", required=True, help="human reviewer id")
    review.add_argument("--notes", default=None)
    review.set_defaults(func=_cmd_review)

    brief = sub.add_parser("brief", help="draft the daily market briefing")
    brief.add_argument("--date", required=True, help="UTC date YYYY-MM-DD")
    brief.add_argument("--provider", choices=["anthropic", "fake"], default="anthropic")
    brief.add_argument("--no-persist", action="store_true", help="do not store the AI output")
    brief.set_defaults(func=_cmd_brief)

    lst = sub.add_parser("list", help="list AI outputs")
    lst.add_argument("--status", choices=["draft", "reviewed", "accepted", "rejected"])
    lst.add_argument("--task-type", default=None)
    lst.add_argument("--limit", type=int, default=50)
    lst.set_defaults(func=_cmd_list)

    prompts = sub.add_parser("prompts", help="list prompt versions; --lock publishes new ones")
    prompts.add_argument("--lock", action="store_true")
    prompts.set_defaults(func=_cmd_prompts)

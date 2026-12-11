"""``quantlab research ...`` commands (Engine 03)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, cast

from quantlab.common.config import load_settings
from quantlab.common.datasets import DatasetStore
from quantlab.common.db import transaction
from quantlab.common.timeutils import system_clock
from quantlab.contracts import to_payload
from quantlab.research import report, service, specs, studies
from quantlab.research import repository as repo
from quantlab.research.decision import RULE_ID
from quantlab.research.repository import Actor, ResearchStateError


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, default=str, sort_keys=True))


def _store() -> DatasetStore:
    return DatasetStore(load_settings().data_dir)


def _read_json(path: str) -> dict[str, Any]:
    data = json.loads(Path(path).read_text())
    if not isinstance(data, dict):
        raise SystemExit(f"{path}: expected a JSON object")
    return data


def _actor(name: str | None) -> Actor:
    return Actor("human", name) if name else repo.SYSTEM


def _cmd_question_add(args: argparse.Namespace) -> int:
    q = specs.make_question(
        title=args.title,
        description=args.description or args.title,
        observation=args.observation,
        tags=[t.strip() for t in (args.tags or "").split(",") if t.strip()],
        priority=args.priority,
        created_at=system_clock(),
    )
    with transaction(load_settings().database_url) as conn:
        new = repo.add_question(conn, q, _actor(args.by))
    _print({"question_id": q.question_id, "new": new})
    return 0


def _cmd_hypothesis_add(args: argparse.Namespace) -> int:
    spec = _read_json(args.file)
    hyp = specs.hypothesis_from_spec(spec, created_at=system_clock())
    with transaction(load_settings().database_url) as conn:
        new = repo.add_hypothesis(conn, hyp, _actor(args.by), tags=spec.get("tags"))
    _print({"hypothesis_id": hyp.hypothesis_id, "new": new})
    return 0


def _cmd_hypothesis_review(args: argparse.Namespace) -> int:
    with transaction(load_settings().database_url) as conn:
        repo.review_hypothesis(conn, args.id, Actor("human", args.human), args.decision, args.note)
    _print({"hypothesis_id": args.id, "review_status": args.decision})
    return 0


def _run_summary(out: Any) -> dict[str, Any]:
    r = out.result
    return {
        "run_id": r.run_id,
        "result_id": r.result_id,
        "status": r.status,
        "error": r.error,
        "sample_size": r.sample_size,
        "results_hash": out.results_hash,
        "tests": [
            {
                "name": t.name,
                "h": t.horizon_bars,
                "effect": t.effect_size,
                "p": t.p_value,
                "p_adj": t.p_value_adjusted,
                "significant": t.significant_after_correction,
            }
            for t in r.tests
        ],
        "warnings": r.warnings,
    }


def _cmd_experiment_run(args: argparse.Namespace) -> int:
    store = _store()
    with transaction(load_settings().database_url) as conn:
        if args.file:
            defn = specs.experiment_from_spec(
                conn, store, _read_json(args.file), created_at=system_clock()
            )
            repo.register_experiment(conn, defn, _actor(args.by))
            experiment_id = defn.experiment_id
        else:
            experiment_id = args.experiment_id
        if args.register_only:
            _print({"experiment_id": experiment_id, "registered": True})
            return 0
        out = service.run_and_record(conn, store, experiment_id)
        crit = service.critique(conn, "result", out.result.result_id) if args.critique else None
    _print(
        {
            "experiment_id": experiment_id,
            **_run_summary(out),
            "critique": None if crit is None else {"id": crit.critique_id, "overall": crit.overall},
        }
    )
    return 0 if out.result.status == "completed" else 2


def _cmd_critique(args: argparse.Namespace) -> int:
    target_type, _, target_id = args.target.partition(":")
    if not target_id:
        raise SystemExit("--target must be <hypothesis|experiment|result|finding>:<id>")
    with transaction(load_settings().database_url) as conn:
        c = service.critique(conn, target_type, target_id)
    _print(to_payload(c))
    return 0


def _cmd_finding_decide(args: argparse.Namespace) -> int:
    if bool(args.human) == bool(args.rule):
        raise SystemExit("give exactly one of --human NAME or --rule")
    decider = Actor("human", args.human) if args.human else Actor("system", RULE_ID)
    with transaction(load_settings().database_url) as conn:
        f = service.decide(
            conn,
            args.hypothesis,
            decider=decider,
            conclusion=args.conclusion,
            summary=args.summary,
            evidence_type=args.evidence_type,
            limitations=args.limitation or [],
            result_ids=args.results.split(",") if args.results else None,
        )
    _print(to_payload(f))
    return 0


def _cmd_search(args: argparse.Namespace) -> int:
    with transaction(load_settings().database_url) as conn:
        rows = repo.search(
            conn,
            tag=args.tag,
            status=args.status,
            text=args.text,
            feature=args.feature,
            limit=args.limit,
        )
    _print(rows)
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    with transaction(load_settings().database_url) as conn:
        if args.experiment:
            text = report.experiment_report(conn, args.experiment)
            owner = ("experiment", args.experiment)
        elif args.finding:
            text = report.finding_report(conn, args.finding)
            owner = ("finding", args.finding)
        else:
            raise SystemExit("give --experiment or --finding")
        if args.store:
            repo.store_artifact(
                conn, owner_type=owner[0], owner_id=owner[1], kind="report_markdown", content=text
            )
    if args.out:
        Path(args.out).write_text(text)
    else:
        sys.stdout.write(text)
    return 0


def _cmd_event_study(args: argparse.Namespace) -> int:
    """Event study from Engine 02 ``EventStudyRequest`` records under a hypothesis."""
    store = _store()
    ids = [i.strip() for i in args.requests.split(",") if i.strip()]
    with transaction(load_settings().database_url) as conn:
        rows = conn.execute(
            "SELECT payload FROM event_studies WHERE request_id = ANY(%s) ORDER BY event_time",
            (ids,),
        ).fetchall()
        if len(rows) != len(ids):
            raise SystemExit("unknown event-study request id(s)")
        reqs = [cast(dict[str, Any], r["payload"]) for r in rows]
        first = reqs[0]
        if any(
            (r["instrument"], r["timeframe"], r["pre_window_bars"], r["post_window_bars"])
            != (
                first["instrument"],
                first["timeframe"],
                first["pre_window_bars"],
                first["post_window_bars"],
            )
            for r in reqs
        ):
            raise SystemExit("requests must share instrument, timeframe and windows")
        inst = first["instrument"]
        post = int(first["post_window_bars"])
        horizons = sorted({h for h in (1, 4, 12, 24) if h <= post} | {post})
        spec = {
            "hypothesis_id": args.hypothesis,
            "method": "event_study",
            "instrument": inst,
            "timeframe": first["timeframe"],
            "time_range": {"start": args.start or "2017-01-01T00:00:00Z", "end": args.end},
            "datasets": [
                f"candles.{inst['venue']}.{inst['market_type']}.{inst['symbol']}."
                f"{first['timeframe']}"
            ],
            "feature_refs": [],
            "condition": "event_requests: " + ", ".join(ids),
            "label_definition": f"car_log_return; pre={first['pre_window_bars']}; "
            f"n_random={args.n_random}",
            "horizons_bars": horizons,
            "baseline": first["baseline"],
            "statistical_test": {
                "name": "event_t",
                "alpha": args.alpha,
                "alternative": "two-sided",
                "multiple_testing_correction": "holm",
            },
            "overlap_handling": "none",
            "random_seed": args.seed,
        }
        defn = specs.experiment_from_spec(conn, store, spec, created_at=system_clock())
        repo.register_experiment(conn, defn, _actor(args.by))
        out = service.run_and_record(conn, store, defn.experiment_id)
        service.critique(conn, "result", out.result.result_id)
    _print({"experiment_id": defn.experiment_id, **_run_summary(out)})
    return 0 if out.result.status == "completed" else 2


def _cmd_study_run(args: argparse.Namespace) -> int:
    store = _store()
    with transaction(load_settings().database_url) as conn:
        res = studies.run_study(conn, store, args.name, rerun=args.rerun, decide=not args.no_decide)
    _print(
        {
            "question_id": res.question_id,
            "hypotheses": res.hypotheses,
            "experiments": res.experiments,
            "results": res.results,
            "findings": [
                {"finding_id": f.finding_id, "conclusion": f.conclusion} for f in res.findings
            ],
            "report_artifacts": res.reports,
        }
    )
    return 0


def _wrap(fn: Any) -> Any:
    def handler(args: argparse.Namespace) -> int:
        try:
            result: int = fn(args)
            return result
        except ResearchStateError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    return handler


def register(subparsers: Any) -> None:
    research = subparsers.add_parser("research", help="Engine 03: market research")
    sub = research.add_subparsers(dest="research_command", required=True)

    p = sub.add_parser("question-add", help="register a research question")
    p.add_argument("--title", required=True)
    p.add_argument("--description")
    p.add_argument("--observation")
    p.add_argument("--tags", help="comma separated")
    p.add_argument("--priority", choices=["low", "medium", "high"], default="medium")
    p.add_argument("--by", help="human author id")
    p.set_defaults(func=_wrap(_cmd_question_add))

    p = sub.add_parser("hypothesis-add", help="register a hypothesis from a JSON spec")
    p.add_argument("--file", required=True)
    p.add_argument("--by", help="human author id")
    p.set_defaults(func=_wrap(_cmd_hypothesis_add))

    p = sub.add_parser("hypothesis-review", help="human review of an (AI-drafted) hypothesis")
    p.add_argument("--id", required=True)
    p.add_argument("--human", required=True)
    p.add_argument("--decision", choices=["reviewed", "rejected"], required=True)
    p.add_argument("--note")
    p.set_defaults(func=_wrap(_cmd_hypothesis_review))

    p = sub.add_parser("experiment-run", help="pre-register (from --file) and run an experiment")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--file", help="experiment spec JSON")
    g.add_argument("--experiment-id", help="re-run a registered experiment")
    p.add_argument("--register-only", action="store_true")
    p.add_argument("--critique", action="store_true", help="critique the result afterwards")
    p.add_argument("--by", help="human author id")
    p.set_defaults(func=_wrap(_cmd_experiment_run))

    p = sub.add_parser("critique", help="deterministic critique of a stored record")
    p.add_argument("--target", required=True, help="<hypothesis|experiment|result|finding>:<id>")
    p.set_defaults(func=_wrap(_cmd_critique))

    p = sub.add_parser("finding-decide", help="record a finding (human or deterministic rule)")
    p.add_argument("--hypothesis", required=True)
    p.add_argument("--human", help="human decider id")
    p.add_argument("--rule", action="store_true", help=f"apply {RULE_ID}")
    p.add_argument("--conclusion", choices=["accepted", "rejected", "inconclusive"])
    p.add_argument("--summary")
    p.add_argument(
        "--evidence-type", choices=["correlational", "quasi_experimental"], default="correlational"
    )
    p.add_argument("--limitation", action="append")
    p.add_argument("--results", help="comma separated result ids (default: latest per experiment)")
    p.set_defaults(func=_wrap(_cmd_finding_decide))

    p = sub.add_parser("search", help="what was tested / what failed / what survived")
    p.add_argument("--tag")
    p.add_argument(
        "--status",
        help="stage (proposed, experiment_defined, evaluated, critiqued, accepted, rejected, "
        "inconclusive) or 'failed' / 'tested'",
    )
    p.add_argument("--text")
    p.add_argument("--feature", help="feature name or name@version")
    p.add_argument("--limit", type=int, default=100)
    p.set_defaults(func=_wrap(_cmd_search))

    p = sub.add_parser("report", help="markdown report from stored records")
    p.add_argument("--experiment")
    p.add_argument("--finding")
    p.add_argument("--out")
    p.add_argument("--store", action="store_true", help="also store as research artifact")
    p.set_defaults(func=_wrap(_cmd_report))

    p = sub.add_parser("event-study", help="event study from EventStudyRequest ids")
    p.add_argument("--requests", required=True, help="comma separated esr_... ids")
    p.add_argument("--hypothesis", required=True)
    p.add_argument("--start")
    p.add_argument("--end", required=True, help="end of the pre-registered study period")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--n-random", type=int, default=50)
    p.add_argument("--alpha", type=float, default=0.05)
    p.add_argument("--by")
    p.set_defaults(func=_wrap(_cmd_event_study))

    p = sub.add_parser("study-run", help="run a pre-registered example study on real data")
    p.add_argument("--name", choices=sorted(studies.STUDIES), required=True)
    p.add_argument("--rerun", action="store_true")
    p.add_argument("--no-decide", action="store_true")
    p.set_defaults(func=_wrap(_cmd_study_run))

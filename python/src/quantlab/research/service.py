"""Research workflows over the knowledge base (DB orchestration; logic lives in pure modules).

* :func:`run_and_record` - load hash-verified inputs, run, store the run/result/metrics, advance
  the lifecycle (failed runs are stored with their error and do not advance it).
* :func:`critique` - deterministic critique of a hypothesis / experiment / result / finding.
* :func:`decide` - create a ``ResearchFinding`` (human or deterministic rule; never AI), after
  checking the acceptance gates.
"""

from __future__ import annotations

import logging
from datetime import datetime

import polars as pl

from quantlab.common import contract_store
from quantlab.common.datasets import DatasetStore
from quantlab.common.hashing import deterministic_id, new_id
from quantlab.common.log import get_logger, log_event
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import Clock, ensure_utc, system_clock, to_iso_z
from quantlab.contracts import from_payload
from quantlab.contracts.generated.experiment_definition_schema import ExperimentDefinition
from quantlab.contracts.generated.experiment_result_schema import ExperimentResult
from quantlab.contracts.generated.research_critique_schema import ResearchCritique
from quantlab.contracts.generated.research_finding_schema import ResearchFinding
from quantlab.research import critic, data, decision
from quantlab.research import repository as repo
from quantlab.research.analysis import MetricRow
from quantlab.research.lifecycle import stage_after_run
from quantlab.research.repository import SYSTEM, Actor, Conn, ResearchStateError
from quantlab.research.runner import (
    PRODUCER,
    PRODUCER_VERSION,
    EventResolver,
    RunOutput,
    run_experiment,
)

log = get_logger(__name__)
RULE_ACTOR = Actor("system", decision.RULE_ID)


# ------------------------------------------------------------------------------------ runs
def event_request_resolver(conn: Conn) -> EventResolver:
    def resolve(ids: list[str]) -> list[tuple[str, datetime]]:
        rows = conn.execute(
            "SELECT request_id, event_time FROM event_studies WHERE request_id = ANY(%s)",
            (ids,),
        ).fetchall()
        found = {r["request_id"]: ensure_utc(r["event_time"]) for r in rows}
        missing = [i for i in ids if i not in found]
        if missing:
            raise ResearchStateError(f"unknown event-study requests {missing}")
        return [(i, found[i]) for i in ids]

    return resolve


def run_and_record(
    conn: Conn,
    store: DatasetStore,
    experiment_id: str,
    *,
    extra: pl.DataFrame | None = None,
    clock: Clock = system_clock,
    actor: Actor = SYSTEM,
) -> RunOutput:
    """Run a registered experiment on its pinned datasets and persist everything."""
    defn = repo.get_experiment(conn, experiment_id)
    if defn is None:
        raise ResearchStateError(f"unknown experiment {experiment_id}")
    run_id = new_id("run")
    started = clock()
    repo.start_run(
        conn,
        run_id=run_id,
        experiment_id=experiment_id,
        started_at=started,
        random_seed=defn.random_seed,
        dataset_hashes=[d.content_hash for d in defn.datasets],
    )
    times = iter([started])

    def run_clock() -> datetime:
        return next(times, None) or clock()

    out = run_experiment(
        defn,
        lambda: data.load_inputs(store, defn, extra),
        run_id=run_id,
        clock=run_clock,
        event_resolver=event_request_resolver(conn),
    )
    repo.finish_run(
        conn, out.result, out.metrics, duration_ms=out.duration_ms, results_hash=out.results_hash
    )
    rec = repo.require_hypothesis(conn, defn.hypothesis_id)
    target = stage_after_run(rec.stage, out.result.status == "completed")
    if target is not None:
        repo.set_hypothesis_stage(conn, defn.hypothesis_id, target, actor, f"run {run_id}")
    if defn.condition.strip().startswith("event_requests:") and out.result.status == "completed":
        ids = [t.strip() for t in defn.condition.split(":", 1)[1].split(",") if t.strip()]
        conn.execute(
            "UPDATE event_studies SET status='completed', result_ref=%s WHERE request_id = ANY(%s)",
            (out.result.result_id, ids),
        )
    log_event(
        log,
        "research.run.finished",
        level=logging.INFO if out.result.status == "completed" else logging.WARNING,
        experiment_id=experiment_id,
        run_id=run_id,
        status=out.result.status,
        error=out.result.error,
        sample_size=out.result.sample_size,
        duration_ms=out.duration_ms,
        results_hash=out.results_hash,
    )
    return out


def latest_results(
    conn: Conn, hypothesis_id: str
) -> list[tuple[ExperimentDefinition, ExperimentResult]]:
    """Latest completed result per experiment (latest failed one if none completed)."""
    out = []
    for d in repo.experiments_for(conn, hypothesis_id):
        results = repo.results_for(conn, d.experiment_id)
        completed = [r for r in results if r.status == "completed"]
        pick = completed[-1] if completed else (results[-1] if results else None)
        if pick is not None:
            out.append((d, pick))
    return out


# ------------------------------------------------------------------------------- critiques
def _data_quality(conn: Conn, defn: ExperimentDefinition) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    start, end = ensure_utc(defn.time_range.start), ensure_utc(defn.time_range.end)
    for ref in defn.datasets:
        reports = repo.data_quality_status(conn, ref.dataset_id, ref.dataset_version)
        # only reports overlapping the tested range are relevant
        out[f"{ref.dataset_id}@{ref.dataset_version}"] = [
            r["status"] for r in reports if r["time_start"] < end and r["time_end"] >= start
        ]
    return out


def critic_context(conn: Conn, target_type: str, target_id: str) -> critic.CriticContext:
    ctx = critic.CriticContext()
    defn: ExperimentDefinition | None = None
    if target_type == "result":
        ctx.result = repo.get_result(conn, target_id)
        if ctx.result is None:
            raise ResearchStateError(f"unknown result {target_id}")
        defn = repo.get_experiment(conn, ctx.result.experiment_id)
        ctx.metrics = repo.metrics_for(conn, ctx.result.run_id)
    elif target_type == "experiment":
        defn = repo.get_experiment(conn, target_id)
        if defn is None:
            raise ResearchStateError(f"unknown experiment {target_id}")
    elif target_type == "hypothesis":
        ctx.hypothesis = repo.require_hypothesis(conn, target_id).hypothesis
        exps = repo.experiments_for(conn, target_id)
        defn = exps[-1] if exps else None
    elif target_type == "finding":
        ctx.finding = repo.get_finding(conn, target_id)
        if ctx.finding is None:
            raise ResearchStateError(f"unknown finding {target_id}")
        ctx.hypothesis = repo.require_hypothesis(conn, ctx.finding.hypothesis_id).hypothesis
    if defn is not None:
        ctx.definition = defn
        ctx.hypothesis = repo.require_hypothesis(conn, defn.hypothesis_id).hypothesis
        ctx.data_quality = _data_quality(conn, defn)
    if ctx.hypothesis is not None:
        family = repo.experiments_for(conn, ctx.hypothesis.hypothesis_id)
        ctx.family_size = len(family)
        ctx.family_methods = [d.method for d in family]
    return ctx


def critique(
    conn: Conn, target_type: str, target_id: str, *, clock: Clock = system_clock
) -> ResearchCritique:
    """Deterministic critique of a stored record; stored (idempotent) and returned. A critique
    of a result moves its hypothesis from ``evaluated`` to ``critiqued``."""
    ctx = critic_context(conn, target_type, target_id)
    issues = critic.evaluate(target_type, ctx)
    model = critic.build_critique(target_type, target_id, issues, clock())
    existing = conn.execute(
        "SELECT payload FROM research_critiques WHERE critique_id=%s", (model.critique_id,)
    ).fetchone()
    if existing is not None:
        model = from_payload(ResearchCritique, existing["payload"])
    else:
        repo.store_critique(conn, model)
    if target_type == "result" and ctx.hypothesis is not None:
        rec = repo.require_hypothesis(conn, ctx.hypothesis.hypothesis_id)
        if rec.stage == "evaluated":
            repo.set_hypothesis_stage(
                conn, rec.hypothesis.hypothesis_id, "critiqued", SYSTEM, f"critique {target_id}"
            )
    return model


def blocking_critiques(
    conn: Conn, hypothesis_id: str, results: list[ExperimentResult]
) -> tuple[list[str], list[ResearchCritique]]:
    """(blocking descriptions, latest deterministic critiques of the results).

    Blocking: the latest deterministic critique of a cited result has blocking issues, or any
    AI/human critique of the hypothesis / its experiments / the cited results has blocking
    issues and has not been rejected in human review."""
    blocking: list[str] = []
    det: list[ResearchCritique] = []
    for r in results:
        crits = repo.critiques_for(conn, "result", r.result_id)
        latest = [c for c in crits if c.critic == "deterministic"]
        if not latest:
            raise ResearchStateError(f"result {r.result_id} has no deterministic critique yet")
        det.append(latest[-1])
        blocking += [
            f"{r.result_id}: {i.description}" for i in latest[-1].issues if i.severity == "blocking"
        ]
    targets = [("hypothesis", hypothesis_id)]
    targets += [("experiment", d.experiment_id) for d in repo.experiments_for(conn, hypothesis_id)]
    targets += [("result", r.result_id) for r in results]
    for ttype, tid in targets:
        for c in repo.critiques_for(conn, ttype, tid):
            if c.critic == "deterministic" or c.review_status == "rejected":
                continue
            blocking += [
                f"{c.critic} critique {c.critique_id}: {i.description}"
                for i in c.issues
                if i.severity == "blocking"
            ]
    return blocking, det


# -------------------------------------------------------------------------------- findings
def _fmt(x: float | None, spec: str = ".4g") -> str:
    return "n/a" if x is None else format(x, spec)


def _auto_summary(outcome: decision.RuleOutcome, statement: str) -> str:
    lines = [
        f"Hypothesis: {statement}",
        f"Pre-registered rule {decision.RULE_ID} -> {outcome.conclusion} "
        f"(family correction {outcome.correction}, alpha={outcome.alpha}).",
    ]
    for f in outcome.family:
        if not f.primary:
            continue
        lines.append(
            f"- {f.experiment_id} {f.name} h={f.horizon_bars}: effect={_fmt(f.effect_size)} "
            f"(standardised CI {_fmt(f.effect_ci_low)}..{_fmt(f.effect_ci_high)}), "
            f"p={_fmt(f.p_value)}, family-adjusted p={_fmt(f.family_p_adjusted)}"
        )
    lines.append("Reasons: " + "; ".join(outcome.reasons))
    lines.append("Evidence is an association in historical data, not a causal mechanism.")
    return "\n".join(lines)


def decide(
    conn: Conn,
    hypothesis_id: str,
    *,
    decider: Actor,
    conclusion: str | None = None,
    summary: str | None = None,
    evidence_type: str = "correlational",
    limitations: list[str] | None = None,
    result_ids: list[str] | None = None,
    clock: Clock = system_clock,
) -> ResearchFinding:
    """Record a finding. ``decider`` is a human (gives ``conclusion``) or the deterministic
    rule (``Actor('system', RULE_ID)``; conclusion computed). AI can never decide.

    Gates: hypothesis stage ``critiqued``; every cited result critiqued deterministically;
    acceptance additionally needs completed results, no blocking critique and at least one
    test significant after family correction (and, for the rule, the full rule)."""
    if decider.type == "ai":
        raise ResearchStateError("AI cannot decide research findings")
    if decider.type == "system" and decider.id != decision.RULE_ID:
        raise ResearchStateError(f"system decisions must use {decision.RULE_ID}")
    rec = repo.require_hypothesis(conn, hypothesis_id)
    if rec.stage != "critiqued":
        raise ResearchStateError(
            f"hypothesis is at stage {rec.stage!r}; a finding needs stage 'critiqued' "
            "(run experiments and critique their results first)"
        )
    pairs = latest_results(conn, hypothesis_id)
    if result_ids is not None:
        by_id = {
            r.result_id: (d, r)
            for d in repo.experiments_for(conn, hypothesis_id)
            for r in repo.results_for(conn, d.experiment_id)
        }
        unknown = [i for i in result_ids if i not in by_id]
        if unknown:
            raise ResearchStateError(f"results {unknown} do not belong to {hypothesis_id}")
        pairs = [by_id[i] for i in result_ids]
    if not pairs:
        raise ResearchStateError("no experiment results to base a finding on")
    results = [r for _, r in pairs]
    blocking, det = blocking_critiques(conn, hypothesis_id, results)
    items = [(d, r, repo.metrics_for(conn, r.run_id)) for d, r in pairs]
    outcome = decision.evaluate_rule(
        rec.hypothesis.expected_direction, items, blocking_critique=bool(blocking)
    )
    notes: list[str] = []
    if decider.type == "system":
        final = outcome.conclusion
    else:
        if conclusion not in ("accepted", "rejected", "inconclusive"):
            raise ValueError("a human decision needs conclusion accepted/rejected/inconclusive")
        final = conclusion
        if final != outcome.conclusion:
            notes.append(
                f"Human decision {final!r} differs from the pre-registered rule outcome "
                f"{outcome.conclusion!r} ({'; '.join(outcome.reasons)})."
            )
    completed = [r for r in results if r.status == "completed"]
    if final == "accepted":
        if len(completed) != len(results):
            raise ResearchStateError("accepting requires completed results only")
        if blocking:
            raise ResearchStateError(
                "cannot accept with blocking critique issues: " + "; ".join(blocking)
            )
        if not any(
            f.family_p_adjusted is not None and f.family_p_adjusted <= outcome.alpha
            for f in outcome.family
        ):
            raise ResearchStateError(
                "cannot accept: no test is significant after family-wise correction"
            )
    if final == "rejected" and not completed:
        raise ResearchStateError("rejecting requires at least one completed result")
    lims = list(limitations or [])
    lims += notes
    lims += [w for r in results for w in r.warnings][:20]
    lims += [
        f"critique: {i.description}"
        for c in det
        for i in c.issues
        if i.severity in ("major", "blocking")
    ]
    if evidence_type == "correlational":
        lims.append("Correlational evidence from historical data; no causal claim is made.")
    periods = [
        {"start": to_iso_z(d.time_range.start), "end": to_iso_z(d.time_range.end)} for d, _ in pairs
    ]
    regimes = sorted(
        {
            m.group
            for _, r in pairs
            for m in repo.metrics_for(conn, r.run_id)
            if m.metric == "split.n_treatment" and not m.group.startswith("year=")
        }
    )
    decided_by = {"type": "human" if decider.type == "human" else "rule", "id": decider.id}
    rids = [r.result_id for r in results]
    finding_id = deterministic_id("fnd", hypothesis_id, rids, final, decided_by)
    if repo.get_finding(conn, finding_id) is not None:
        raise ResearchStateError(f"finding {finding_id} already recorded")
    payload = {
        "schema_version": "1.0.0",
        "finding_id": finding_id,
        "hypothesis_id": hypothesis_id,
        "experiment_result_ids": rids,
        "conclusion": final,
        "summary": summary or _auto_summary(outcome, rec.hypothesis.statement),
        "evidence_type": evidence_type,
        "limitations": list(dict.fromkeys(lims)),
        "periods_tested": periods,
        "regimes_tested": regimes,
        "critique_ids": [c.critique_id for c in det],
        "decided_by": decided_by,
        "review_status": "reviewed" if decider.type == "human" else "draft",
        "provenance": provenance(
            PRODUCER,
            PRODUCER_VERSION,
            sources=[{"kind": "contract", "ref": f"ExperimentResult:{i}"} for i in rids],
            created_at=clock(),
            notes=f"{decision.RULE_ID} outcome={outcome.conclusion}",
        ),
    }
    finding = from_payload(ResearchFinding, payload)
    ctx = critic.CriticContext(
        hypothesis=rec.hypothesis,
        finding=finding,
        result=completed[0] if completed else None,
        family_methods=[d.method for d, _ in pairs],
    )
    if completed:
        # significance claims are checked against every cited completed result
        merged = completed[0].model_copy(update={"tests": [t for r in completed for t in r.tests]})
        ctx.result = merged
    issues = critic.evaluate("finding", ctx)
    bad = [i for i in issues if i.severity == "blocking"]
    if bad:
        raise ResearchStateError(
            "finding refused by the deterministic critic: " + "; ".join(i.description for i in bad)
        )
    repo.store_finding(conn, finding)
    repo.store_critique(conn, critic.build_critique("finding", finding_id, issues, clock()))
    repo.set_hypothesis_stage(conn, hypothesis_id, final, decider, f"finding {finding_id}")
    q = repo.get_question(conn, rec.hypothesis.question_id)
    if q is not None and q.status == "in_progress":
        repo.set_question_status(conn, q.question_id, "answered", decider, f"finding {finding_id}")
    contract_store.audit(
        conn,
        actor_type=decider.type,
        actor_id=decider.id,
        action=f"research.finding.{final}",
        subject_type="ResearchFinding",
        subject_id=finding_id,
        details={"hypothesis_id": hypothesis_id, "rule_outcome": outcome.conclusion},
    )
    return finding


def metrics_by_result(conn: Conn, result: ExperimentResult) -> list[MetricRow]:
    return repo.metrics_for(conn, result.run_id)

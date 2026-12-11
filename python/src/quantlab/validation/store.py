"""DB side of validation: independent re-run from the registry + pinned datasets, pre-declared
splits, persistence (``validation_runs``, ``validation_metrics``, contract store, audit log).

:func:`run_validation` is what the CLI and the approval workflow call:

1. load the **registered** spec (``quantlab.strategy.registry.require_spec``) - never a file;
2. declare the IS/OOS split on the first request for this exact version, and compare it on
   every later request (``validation_splits``, append-only);
3. load the data with the request's pinned dataset versions, **as of the OOS end** for OOS
   stages and **as of the IS end** before that (the OOS is not even read), and verify every
   dataset file against its SHA-256;
4. gather prior use of the data (Engine 05 parameter searches / runs, other versions' OOS);
5. run :func:`quantlab.validation.runner.validate`, then persist and publish the report.
Failed runs are stored too (``status='failed'``).
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from quantlab.common import contract_store
from quantlab.common.datasets import DatasetIntegrityError, DatasetStore
from quantlab.common.hashing import new_id, sha256_file, sha256_json
from quantlab.common.log import get_logger, log_event
from quantlab.common.provenance import code_commit
from quantlab.common.timeutils import ensure_utc
from quantlab.contracts import from_payload, to_payload
from quantlab.contracts.generated.common_schema import Actor
from quantlab.contracts.generated.strategy_candidate_schema import StrategyCandidate
from quantlab.contracts.generated.validation_report_schema import ValidationReport
from quantlab.contracts.generated.validation_request_schema import ValidationRequest
from quantlab.strategy.data import load_strategy_data
from quantlab.strategy.registry import require_spec
from quantlab.validation.leakage import SplitContext, Window
from quantlab.validation.policy import DEFAULT_POLICY, GatePolicy, stage_index
from quantlab.validation.runner import (
    ValidationInputs,
    ValidationOutcome,
    validate,
)
from quantlab.validation.walkforward import ParameterSelector

log = get_logger(__name__)


class ValidationRunError(RuntimeError):
    def __init__(self, report_id: str, error: str) -> None:
        super().__init__(f"validation run {report_id} failed: {error}")
        self.report_id = report_id
        self.error = error


def parse_actor(actor: str) -> Actor:
    """``'human:alice'`` / ``'system:x'`` / ``'ai:model'`` -> Actor (type prefix required)."""
    kind, sep, ident = actor.partition(":")
    if not sep or kind not in {"human", "system", "ai"} or not ident:
        raise ValueError(f"invalid actor {actor!r}; use human:<id>, system:<id> or ai:<id>")
    return Actor(type=kind, id=ident)


def actor_str(actor: Actor) -> str:
    return f"{actor.type}:{actor.id}"


# --------------------------------------------------------------------------- prior use
def _window(row: Mapping[str, Any], a: str, b: str) -> Window:
    return ensure_utc(row[a]), ensure_utc(row[b])


def declared_split(
    conn: psycopg.Connection[Any], strategy_id: str, version: str
) -> tuple[Window, Window] | None:
    row = conn.execute(
        "SELECT * FROM validation_splits WHERE strategy_id=%s AND version=%s",
        (strategy_id, version),
    ).fetchone()
    if row is None:
        return None
    return _window(row, "is_start", "is_end"), _window(row, "oos_start", "oos_end")


def split_context(conn: psycopg.Connection[Any], strategy_id: str, version: str) -> SplitContext:
    declared = declared_split(conn, strategy_id, version)
    selection: list[tuple[str, Window]] = []
    for r in conn.execute(
        "SELECT search_id, version, time_start, time_end FROM parameter_searches WHERE strategy_id=%s",
        (strategy_id,),
    ).fetchall():
        selection.append(
            (
                f"parameter_search {r['search_id']} ({r['version']})",
                _window(r, "time_start", "time_end"),
            )
        )
    exploration: list[tuple[str, Window]] = []
    for r in conn.execute(
        """SELECT run_id, version, purpose, time_start, time_end FROM backtest_runs
           WHERE strategy_id=%s AND status='completed' ORDER BY created_at""",
        (strategy_id,),
    ).fetchall():
        item = (
            f"backtest {r['run_id']} ({r['purpose']}, {r['version']})",
            _window(r, "time_start", "time_end"),
        )
        (selection if r["purpose"] == "param_search" else exploration).append(item)
    prior = [
        (f"{r['version']} report {r['report_id']}", _window(r, "oos_start", "oos_end"))
        for r in conn.execute(
            """SELECT report_id, version, oos_start, oos_end FROM validation_runs
               WHERE strategy_id=%s AND version<>%s AND oos_evaluated AND status='completed'""",
            (strategy_id, version),
        ).fetchall()
    ]
    return SplitContext(
        declared=None if declared is None else declared[1],
        declared_in_sample=None if declared is None else declared[0],
        selection_windows=tuple(selection),
        exploration_windows=tuple(exploration),
        prior_oos_windows=tuple(prior),
    )


@dataclass(frozen=True)
class TrialInfo:
    n_trials: int | None
    source: str
    trial_sharpes: list[float]


def trial_info(
    conn: psycopg.Connection[Any], strategy_id: str, version: str, candidate_id: str | None
) -> TrialInfo:
    """Parameter-trial disclosure: the StrategyCandidate's ``parameter_trials`` (the named one,
    else the latest for this version), else Engine 05's trial log (distinct parameter sets in
    ``backtest_runs`` + ``parameter_trials``); nothing recorded => undisclosed."""
    sharpes = [
        float(r["s"])
        for r in conn.execute(
            """SELECT (t.metrics->>'sharpe')::float8 AS s FROM parameter_trials t
               JOIN parameter_searches s USING (search_id)
               WHERE s.strategy_id=%s AND t.metrics ? 'sharpe' AND t.metrics->>'sharpe' IS NOT NULL""",
            (strategy_id,),
        ).fetchall()
        if r["s"] is not None and math.isfinite(float(r["s"]))
    ]
    cand: StrategyCandidate | None = None
    if candidate_id is not None:
        cand = contract_store.get(conn, StrategyCandidate, candidate_id)
        if cand is None:
            raise ValueError(f"StrategyCandidate {candidate_id} not found")
        if (cand.strategy.strategy_id, cand.strategy.strategy_version) != (strategy_id, version):
            raise ValueError(f"candidate {candidate_id} is for another strategy version")
    else:
        row = conn.execute(
            """SELECT candidate_id FROM strategy_candidates WHERE strategy_id=%s AND version=%s
               ORDER BY created_at DESC LIMIT 1""",
            (strategy_id, version),
        ).fetchone()
        if row is not None:
            cand = contract_store.get(conn, StrategyCandidate, str(row["candidate_id"]))
    log_n = conn.execute(
        """SELECT count(DISTINCT h) AS n FROM (
               SELECT params_hash AS h FROM backtest_runs WHERE strategy_id=%s AND params_hash <> ''
               UNION
               SELECT t.params_hash FROM parameter_trials t JOIN parameter_searches s USING (search_id)
               WHERE s.strategy_id=%s) x""",
        (strategy_id, strategy_id),
    ).fetchone()
    n_log = int(log_n["n"]) if log_n is not None else 0
    if cand is not None:
        # the trial log may have grown since the candidate was proposed: use the larger count
        n = max(int(cand.parameter_trials), n_log)
        return TrialInfo(n, f"candidate {cand.candidate_id} (+ Engine 05 trial log)", sharpes)
    if n_log > 0:
        return TrialInfo(n_log, "Engine 05 trial log", sharpes)
    return TrialInfo(None, "undisclosed: no candidate and no Engine 05 trial record", sharpes)


def _verify_file(store: DatasetStore) -> Any:
    def check(ref: Mapping[str, Any]) -> bool:
        try:
            path = store.path_for(str(ref["uri"]))
            return path.exists() and sha256_file(path) == ref["content_hash"]
        except (OSError, DatasetIntegrityError, ValueError):
            return False

    return check


# --------------------------------------------------------------------------- run + persist
def run_validation(
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    request: ValidationRequest,
    *,
    policy: GatePolicy = DEFAULT_POLICY,
    actor: Actor | None = None,
    selector: ParameterSelector | None = None,
    now: datetime | None = None,
) -> ValidationOutcome:
    """Validate, persist and publish (commits nothing; the caller owns the transaction)."""
    actor = actor or request.requested_by
    sid, ver = request.strategy.strategy_id, request.strategy.strategy_version
    stage = str(request.target_stage)
    spec = require_spec(conn, sid, ver)
    is_w = (ensure_utc(request.in_sample.start), ensure_utc(request.in_sample.end))
    oos_w = (ensure_utc(request.out_of_sample.start), ensure_utc(request.out_of_sample.end))
    use_oos = stage_index(stage) >= stage_index("out_of_sample_validation")
    ctx = split_context(conn, sid, ver)
    if ctx.declared is None and is_w[0] < is_w[1] <= oos_w[0] < oos_w[1]:
        conn.execute(
            """INSERT INTO validation_splits (strategy_id, version, is_start, is_end, oos_start,
                   oos_end, request_id, declared_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (sid, ver, *is_w, *oos_w, request.request_id, actor_str(actor)),
        )
        contract_store.audit(
            conn,
            actor_type=actor.type,
            actor_id=actor.id,
            action="validation_split_declared",
            subject_type="strategy_version",
            subject_id=f"{sid}@{ver}",
            details={"in_sample": [str(x) for x in is_w], "out_of_sample": [str(x) for x in oos_w]},
        )
    trials = trial_info(conn, sid, ver, request.candidate_id)
    report_id = None
    try:
        with conn.transaction():
            pins = {d.dataset_id: d.dataset_version for d in request.datasets}
            data = load_strategy_data(
                conn, store, spec, end=oos_w[1] if use_oos else is_w[1], pinned=pins
            )
            outcome = validate(
                ValidationInputs(
                    request=request,
                    spec=spec,
                    data=data,
                    n_trials=trials.n_trials,
                    trials_source=trials.source,
                    trial_sharpes=trials.trial_sharpes or None,
                    split_context=ctx,
                    verify_file=_verify_file(store),
                    selector=selector,
                    now=now,
                    current_code_commit=code_commit(),
                ),
                policy=policy,
            )
            report_id = outcome.report.report_id
            outcome.details["parameter_trials"] = {"n": trials.n_trials, "source": trials.source}
            outcome.details["data_unavailable"] = list(data.unavailable)
            _persist(conn, request, outcome, policy, actor, is_w, oos_w, use_oos)
    except Exception as exc:
        rid = report_id or new_id("vr")
        _record_failure(conn, request, rid, policy, actor, is_w, oos_w, exc)
        raise ValidationRunError(rid, f"{type(exc).__name__}: {exc}") from exc
    log_event(
        log,
        "validation_completed",
        report_id=outcome.report.report_id,
        strategy=f"{sid}@{ver}",
        stage=stage,
        decision=outcome.report.decision,
    )
    return outcome


def _persist(  # noqa: PLR0917
    conn: psycopg.Connection[Any],
    request: ValidationRequest,
    outcome: ValidationOutcome,
    policy: GatePolicy,
    actor: Actor,
    is_w: Window,
    oos_w: Window,
    use_oos: bool,
) -> None:
    rep = outcome.report
    payload = to_payload(rep)
    contract_store.publish(conn, request)
    conn.execute(
        """INSERT INTO validation_runs (report_id, request_id, strategy_id, version, target_stage,
               status, decision, is_start, is_end, oos_start, oos_end, oos_evaluated,
               gate_policy_id, gate_policy_version, gate_policy_hash, gate_policy, request, report,
               report_hash, details, random_seed, code_commit, created_by)
           VALUES (%s,%s,%s,%s,%s,'completed',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            rep.report_id,
            request.request_id,
            rep.strategy.strategy_id,
            rep.strategy.strategy_version,
            str(rep.target_stage),
            rep.decision,
            *is_w,
            *oos_w,
            use_oos,
            policy.policy_id,
            policy.version,
            policy.content_hash,
            Jsonb(policy.to_json()),
            Jsonb(to_payload(request)),
            Jsonb(payload),
            sha256_json(payload),
            Jsonb(outcome.details),
            rep.random_seed,
            code_commit(),
            actor_str(actor),
        ),
    )
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO validation_metrics (report_id, name, value) VALUES (%s,%s,%s)",
            [(rep.report_id, k, v) for k, v in sorted(outcome.metrics.items())],
        )
    contract_store.publish(conn, rep)
    contract_store.audit(
        conn,
        actor_type=actor.type,
        actor_id=actor.id,
        action="validation_report_created",
        subject_type="strategy_version",
        subject_id=f"{rep.strategy.strategy_id}@{rep.strategy.strategy_version}",
        details={
            "report_id": rep.report_id,
            "target_stage": str(rep.target_stage),
            "decision": rep.decision,
            "failed_gates": [g.gate for g in outcome.gates if not g.passed],
            "gate_policy": policy.ref(),
        },
    )


def _record_failure(  # noqa: PLR0917
    conn: psycopg.Connection[Any],
    request: ValidationRequest,
    report_id: str,
    policy: GatePolicy,
    actor: Actor,
    is_w: Window,
    oos_w: Window,
    exc: Exception,
) -> None:
    with conn.transaction():
        conn.execute(
            """INSERT INTO validation_runs (report_id, request_id, strategy_id, version,
                   target_stage, status, decision, is_start, is_end, oos_start, oos_end,
                   oos_evaluated, gate_policy_id, gate_policy_version, gate_policy_hash,
                   gate_policy, request, error, random_seed, code_commit, created_by)
               VALUES (%s,%s,%s,%s,%s,'failed',NULL,%s,%s,%s,%s,false,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                report_id,
                request.request_id,
                request.strategy.strategy_id,
                request.strategy.strategy_version,
                str(request.target_stage),
                *is_w,
                *oos_w,
                policy.policy_id,
                policy.version,
                policy.content_hash,
                Jsonb(policy.to_json()),
                Jsonb(to_payload(request)),
                f"{type(exc).__name__}: {exc}",
                request.random_seed,
                code_commit(),
                actor_str(actor),
            ),
        )
        contract_store.audit(
            conn,
            actor_type=actor.type,
            actor_id=actor.id,
            action="validation_run_failed",
            subject_type="strategy_version",
            subject_id=f"{request.strategy.strategy_id}@{request.strategy.strategy_version}",
            details={"report_id": report_id, "error": f"{type(exc).__name__}: {exc}"},
        )


# --------------------------------------------------------------------------- queries
def get_report(conn: psycopg.Connection[Any], report_id: str) -> ValidationReport | None:
    row = conn.execute(
        "SELECT report FROM validation_runs WHERE report_id=%s AND status='completed'", (report_id,)
    ).fetchone()
    return None if row is None else from_payload(ValidationReport, row["report"])


def get_run(conn: psycopg.Connection[Any], report_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM validation_runs WHERE report_id=%s", (report_id,)).fetchone()
    return None if row is None else dict(row)


def report_metrics(conn: psycopg.Connection[Any], report_id: str) -> dict[str, float | None]:
    rows = conn.execute(
        "SELECT name, value FROM validation_metrics WHERE report_id=%s ORDER BY name", (report_id,)
    ).fetchall()
    return {str(r["name"]): r["value"] for r in rows}


def list_runs(
    conn: psycopg.Connection[Any], strategy_id: str | None = None, version: str | None = None
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT report_id, strategy_id, version, target_stage, status, decision, oos_start,
                  oos_end, gate_policy_id, gate_policy_version, error, created_by, created_at
           FROM validation_runs
           WHERE (%(s)s::text IS NULL OR strategy_id=%(s)s) AND (%(v)s::text IS NULL OR version=%(v)s)
           ORDER BY created_at DESC""",
        {"s": strategy_id, "v": version},
    ).fetchall()
    return [dict(r) for r in rows]


def failed_gates(report: ValidationReport) -> Sequence[str]:
    return [g.gate for g in report.gates if not g.passed]

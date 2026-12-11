"""Candidate ranking: ``StrategyCandidate`` records proposed to Engine 06.

A candidate can only *request* ``exploratory_backtest`` or ``methodology_review``
(:data:`REQUESTABLE_STAGES`); anything later in the promotion lifecycle (OOS, walk-forward,
paper, human approval, live eligibility) is granted exclusively by Engine 06. Benchmarks are
never candidates. The DB enforces the same stage restriction with a CHECK constraint.

``rank_score`` orders candidates for review, it is not an approval criterion: annualised net
Sharpe minus a multiple-testing haircut ``sqrt(2 ln N) / sqrt(years)`` (the approximate
expected maximum Sharpe of ``N`` independent zero-skill trials, ``N`` = parameter sets
evaluated for the strategy). Null when Sharpe is undefined.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from quantlab.common import contract_store
from quantlab.common.hashing import new_id
from quantlab.common.provenance import provenance
from quantlab.contracts import from_payload, to_payload
from quantlab.contracts.generated.strategy_candidate_schema import StrategyCandidate
from quantlab.strategy.registry import parse_actor, require_spec
from quantlab.strategy.search import parameter_trial_count

PRODUCER = "engine05.strategy.candidates"
PRODUCER_VERSION = "1.0.0"
REQUESTABLE_STAGES = ("exploratory_backtest", "methodology_review")


class SelfApprovalError(PermissionError):
    """Engine 05 tried to request a stage only Engine 06 can grant."""


def rank_score(metrics: dict[str, Any], n_trials: int, years: float) -> float | None:
    sharpe = metrics.get("sharpe")
    if sharpe is None or years <= 0:
        return None
    haircut = math.sqrt(2 * math.log(n_trials)) / math.sqrt(years) if n_trials > 1 else 0.0
    return float(sharpe) - haircut


def create_candidate(
    conn: psycopg.Connection[Any],
    strategy_id: str,
    version: str,
    run_ids: Sequence[str],
    *,
    requested_stage: str = "exploratory_backtest",
    notes: str | None = None,
    actor: str = "system:engine05",
) -> StrategyCandidate:
    if requested_stage not in REQUESTABLE_STAGES:
        raise SelfApprovalError(
            f"Engine 05 may only request {REQUESTABLE_STAGES}; {requested_stage!r} is granted by "
            "Engine 06 (a strategy cannot approve itself)"
        )
    kind, actor_id = parse_actor(actor)
    spec = require_spec(conn, strategy_id, version)
    if spec.family == "benchmark":
        raise ValueError("benchmarks are never candidates")
    if not run_ids:
        raise ValueError("a candidate needs at least one completed backtest run")
    runs = []
    for rid in run_ids:
        row = conn.execute(
            "SELECT run_id, strategy_id, version, status, metrics, time_start, time_end FROM backtest_runs WHERE run_id=%s",
            (rid,),
        ).fetchone()
        if row is None or row["status"] != "completed":
            raise ValueError(f"run {rid} not found or not completed")
        if (row["strategy_id"], row["version"]) != (strategy_id, version):
            raise ValueError(f"run {rid} belongs to {row['strategy_id']} {row['version']}")
        runs.append(row)
    primary = runs[0]
    n_trials = parameter_trial_count(conn, strategy_id)
    years = (primary["time_end"] - primary["time_start"]).total_seconds() / (365 * 86400)
    score = rank_score(primary["metrics"], n_trials, years)
    payload = {
        "schema_version": "1.0.0",
        "candidate_id": new_id("cand"),
        "strategy": {"strategy_id": strategy_id, "strategy_version": version},
        "backtest_run_ids": list(run_ids),
        "in_sample_metrics": primary["metrics"],
        "parameter_trials": n_trials,
        "requested_stage": requested_stage,
        "rank_score": score,
        "notes": notes,
        "provenance": provenance(
            PRODUCER,
            PRODUCER_VERSION,
            [
                {"kind": "experiment_run", "ref": r, "content_hash": None, "retrieved_at": None}
                for r in run_ids
            ],
        ),
    }
    cand = from_payload(StrategyCandidate, payload)
    with conn.transaction():
        contract_store.publish(conn, cand)
        conn.execute(
            """INSERT INTO strategy_candidates (candidate_id, strategy_id, version, requested_stage,
                   rank_score, parameter_trials, payload, created_by)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                cand.candidate_id,
                strategy_id,
                version,
                requested_stage,
                score,
                n_trials,
                Jsonb(to_payload(cand)),
                actor_id,
            ),
        )
        contract_store.audit(
            conn,
            actor_type=kind,
            actor_id=actor_id,
            action="strategy_candidate_created",
            subject_type="strategy_version",
            subject_id=f"{strategy_id}@{version}",
            details={"candidate_id": cand.candidate_id, "requested_stage": requested_stage},
        )
    return cand


def list_candidates(
    conn: psycopg.Connection[Any], strategy_id: str | None = None
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT candidate_id, strategy_id, version, requested_stage, rank_score, parameter_trials,
                  created_by, created_at
           FROM strategy_candidates WHERE %s::text IS NULL OR strategy_id=%s
           ORDER BY rank_score DESC NULLS LAST, created_at""",
        (strategy_id, strategy_id),
    ).fetchall()
    return [dict(r) for r in rows]

"""Research knowledge base persistence (tables of migration ``0300_research.sql``).

Every payload is validated against its canonical contract before it is written. Immutable
records (experiment definitions, results, critiques, findings) are additionally published to
the append-only contract store so other engines can consume them; questions and hypotheses
have a mutable lifecycle status and live in their own tables, with every change recorded in
``research_transitions`` (and ``audit_logs`` for decisions).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from quantlab.common import contract_store
from quantlab.common.hashing import deterministic_id, sha256_bytes, sha256_json
from quantlab.contracts import from_payload, to_payload
from quantlab.contracts.generated.experiment_definition_schema import ExperimentDefinition
from quantlab.contracts.generated.experiment_result_schema import ExperimentResult
from quantlab.contracts.generated.hypothesis_schema import Hypothesis
from quantlab.contracts.generated.research_critique_schema import ResearchCritique
from quantlab.contracts.generated.research_finding_schema import ResearchFinding
from quantlab.contracts.generated.research_question_schema import ResearchQuestion
from quantlab.research.analysis import MetricRow
from quantlab.research.lifecycle import (
    STAGE_TO_STATUS,
    check_hypothesis_transition,
    check_question_transition,
    stage_after_experiment_registered,
)

Conn = psycopg.Connection[Any]


class ResearchStateError(RuntimeError):
    """A requested operation is not allowed in the current knowledge-base state."""


@dataclass(frozen=True)
class Actor:
    type: str  # 'human' | 'system' | 'ai'
    id: str

    def __post_init__(self) -> None:
        if self.type not in ("human", "system", "ai") or not self.id:
            raise ValueError(f"invalid actor {self}")


SYSTEM = Actor("system", "engine03.research")


def _transition(
    conn: Conn,
    entity_type: str,
    entity_id: str,
    *,
    from_state: str | None,
    to_state: str,
    actor: Actor,
    reason: str | None,
) -> None:
    conn.execute(
        """INSERT INTO research_transitions
               (entity_type, entity_id, from_state, to_state, actor_type, actor_id, reason)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        (entity_type, entity_id, from_state, to_state, actor.type, actor.id, reason),
    )


# ------------------------------------------------------------------------------- questions
def add_question(conn: Conn, question: ResearchQuestion, actor: Actor) -> bool:
    """Insert a question (idempotent for identical content). Returns True if new."""
    p = to_payload(question)
    existing = conn.execute(
        "SELECT payload FROM research_questions WHERE question_id=%s", (p["question_id"],)
    ).fetchone()
    if existing is not None:
        if sha256_json(existing["payload"]) != sha256_json(p):
            raise ResearchStateError(f"question {p['question_id']} exists with other content")
        return False
    conn.execute(
        """INSERT INTO research_questions (question_id, title, description, observation, status,
               priority, tags, origin, ai_output_id, review_status, payload)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            p["question_id"],
            p["title"],
            p["description"],
            p["observation"],
            p["status"],
            p["priority"],
            p["tags"],
            p["origin"],
            p["ai_output_id"],
            p["review_status"],
            Jsonb(p),
        ),
    )
    _transition(
        conn,
        "question",
        p["question_id"],
        from_state=None,
        to_state=p["status"],
        actor=actor,
        reason="created",
    )
    return True


def get_question(conn: Conn, question_id: str) -> ResearchQuestion | None:
    row = conn.execute(
        "SELECT payload FROM research_questions WHERE question_id=%s", (question_id,)
    ).fetchone()
    return None if row is None else from_payload(ResearchQuestion, row["payload"])


def set_question_status(
    conn: Conn, question_id: str, status: str, actor: Actor, reason: str | None = None
) -> None:
    q = get_question(conn, question_id)
    if q is None:
        raise ResearchStateError(f"unknown question {question_id}")
    if q.status == status:
        return
    check_question_transition(q.status, status)
    p = {**to_payload(q), "status": status}
    from_payload(ResearchQuestion, p)
    conn.execute(
        "UPDATE research_questions SET status=%s, payload=%s, updated_at=now() "
        "WHERE question_id=%s",
        (status, Jsonb(p), question_id),
    )
    _transition(
        conn,
        "question",
        question_id,
        from_state=q.status,
        to_state=status,
        actor=actor,
        reason=reason,
    )


# ------------------------------------------------------------------------------ hypotheses
@dataclass(frozen=True)
class HypothesisRecord:
    hypothesis: Hypothesis
    stage: str
    tags: list[str]


def add_hypothesis(
    conn: Conn, hypothesis: Hypothesis, actor: Actor, tags: list[str] | None = None
) -> bool:
    """Insert a hypothesis at stage ``proposed`` (idempotent). AI-origin hypotheses keep their
    ``draft`` review status until a human reviews them."""
    p = to_payload(hypothesis)
    q = get_question(conn, p["question_id"])
    if q is None:
        raise ResearchStateError(f"unknown question {p['question_id']}")
    if p["status"] != "proposed":
        raise ResearchStateError("new hypotheses must have status 'proposed'")
    existing = conn.execute(
        "SELECT payload FROM hypotheses WHERE hypothesis_id=%s", (p["hypothesis_id"],)
    ).fetchone()
    if existing is not None:
        if sha256_json(existing["payload"]) != sha256_json(p):
            raise ResearchStateError(f"hypothesis {p['hypothesis_id']} exists with other content")
        return False
    feature_refs = sorted({v["feature_ref"] for v in p["variables"] if v["feature_ref"]})
    conn.execute(
        """INSERT INTO hypotheses (hypothesis_id, question_id, statement, stage, status, origin,
               ai_output_id, review_status, expected_direction, feature_refs, tags, payload)
           VALUES (%s,%s,%s,'proposed','proposed',%s,%s,%s,%s,%s,%s,%s)""",
        (
            p["hypothesis_id"],
            p["question_id"],
            p["statement"],
            p["origin"],
            p["ai_output_id"],
            p["review_status"],
            p["expected_direction"],
            feature_refs,
            sorted(set(tags or []) | set(q.tags)),
            Jsonb(p),
        ),
    )
    _transition(
        conn,
        "hypothesis",
        p["hypothesis_id"],
        from_state=None,
        to_state="proposed",
        actor=actor,
        reason="created",
    )
    if q.status == "open":
        set_question_status(conn, q.question_id, "in_progress", actor, "hypothesis added")
    return True


def get_hypothesis(conn: Conn, hypothesis_id: str) -> HypothesisRecord | None:
    row = conn.execute(
        "SELECT payload, stage, tags FROM hypotheses WHERE hypothesis_id=%s", (hypothesis_id,)
    ).fetchone()
    if row is None:
        return None
    return HypothesisRecord(from_payload(Hypothesis, row["payload"]), row["stage"], row["tags"])


def require_hypothesis(conn: Conn, hypothesis_id: str) -> HypothesisRecord:
    rec = get_hypothesis(conn, hypothesis_id)
    if rec is None:
        raise ResearchStateError(f"unknown hypothesis {hypothesis_id}")
    return rec


def set_hypothesis_stage(
    conn: Conn, hypothesis_id: str, target: str, actor: Actor, reason: str | None = None
) -> None:
    rec = require_hypothesis(conn, hypothesis_id)
    check_hypothesis_transition(rec.stage, target)
    status = STAGE_TO_STATUS[target]
    p = {**to_payload(rec.hypothesis), "status": status}
    from_payload(Hypothesis, p)
    conn.execute(
        "UPDATE hypotheses SET stage=%s, status=%s, payload=%s, updated_at=now() "
        "WHERE hypothesis_id=%s",
        (target, status, Jsonb(p), hypothesis_id),
    )
    _transition(
        conn,
        "hypothesis",
        hypothesis_id,
        from_state=rec.stage,
        to_state=target,
        actor=actor,
        reason=reason,
    )


def review_hypothesis(
    conn: Conn, hypothesis_id: str, reviewer: Actor, decision: str, note: str | None = None
) -> None:
    """Human review of a (typically AI-drafted) hypothesis: ``reviewed`` or ``rejected``."""
    if reviewer.type != "human":
        raise ResearchStateError("only a human can review a hypothesis")
    if decision not in ("reviewed", "rejected"):
        raise ValueError("decision must be 'reviewed' or 'rejected'")
    rec = require_hypothesis(conn, hypothesis_id)
    p = {**to_payload(rec.hypothesis), "review_status": decision}
    from_payload(Hypothesis, p)
    conn.execute(
        "UPDATE hypotheses SET review_status=%s, payload=%s, updated_at=now() "
        "WHERE hypothesis_id=%s",
        (decision, Jsonb(p), hypothesis_id),
    )
    contract_store.audit(
        conn,
        actor_type=reviewer.type,
        actor_id=reviewer.id,
        action=f"hypothesis.review.{decision}",
        subject_type="Hypothesis",
        subject_id=hypothesis_id,
        details={"note": note},
    )


# ----------------------------------------------------------------------------- experiments
def definition_hash(defn: ExperimentDefinition) -> str:
    """Hash of the scientific content (excluding provenance timestamps)."""
    p = to_payload(defn)
    p.pop("provenance")
    return sha256_json(p)


def register_experiment(conn: Conn, defn: ExperimentDefinition, actor: Actor) -> bool:
    """Pre-register an immutable experiment definition. Returns True if new.

    Refused for unknown/terminal hypotheses and for AI hypotheses not yet reviewed by a human.
    The same id with a different definition is refused (register a new experiment instead -
    it then counts as another test in the hypothesis' multiple-testing family)."""
    p = to_payload(defn)
    rec = require_hypothesis(conn, p["hypothesis_id"])
    h = rec.hypothesis
    if h.origin == "ai" and h.review_status == "draft":
        raise ResearchStateError("AI-drafted hypothesis must be reviewed by a human first")
    if h.review_status == "rejected":
        raise ResearchStateError("hypothesis was rejected in review")
    dhash = definition_hash(defn)
    existing = conn.execute(
        "SELECT definition_hash FROM experiments WHERE experiment_id=%s", (p["experiment_id"],)
    ).fetchone()
    if existing is not None:
        if existing["definition_hash"] != dhash:
            raise ResearchStateError(
                f"experiment {p['experiment_id']} is already registered with a different "
                "definition; definitions are immutable (register a new experiment id)"
            )
        return False
    target = stage_after_experiment_registered(rec.stage)
    conn.execute(
        """INSERT INTO experiments (experiment_id, hypothesis_id, method, symbol, market_type,
               timeframe, time_start, time_end, feature_refs, definition_hash, payload)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            p["experiment_id"],
            p["hypothesis_id"],
            p["method"],
            p["instrument"]["symbol"],
            p["instrument"]["market_type"],
            p["timeframe"],
            p["time_range"]["start"],
            p["time_range"]["end"],
            p["feature_refs"],
            dhash,
            Jsonb(p),
        ),
    )
    contract_store.publish(conn, defn)
    if target is not None:
        set_hypothesis_stage(
            conn, p["hypothesis_id"], target, actor, f"experiment {p['experiment_id']}"
        )
    return True


def get_experiment(conn: Conn, experiment_id: str) -> ExperimentDefinition | None:
    row = conn.execute(
        "SELECT payload FROM experiments WHERE experiment_id=%s", (experiment_id,)
    ).fetchone()
    return None if row is None else from_payload(ExperimentDefinition, row["payload"])


def experiments_for(conn: Conn, hypothesis_id: str) -> list[ExperimentDefinition]:
    rows = conn.execute(
        "SELECT payload FROM experiments WHERE hypothesis_id=%s ORDER BY created_at, seq",
        (hypothesis_id,),
    ).fetchall()
    return [from_payload(ExperimentDefinition, r["payload"]) for r in rows]


# ------------------------------------------------------------------------------------ runs
def start_run(
    conn: Conn,
    *,
    run_id: str,
    experiment_id: str,
    started_at: datetime,
    random_seed: int | None,
    dataset_hashes: list[str],
) -> None:
    conn.execute(
        """INSERT INTO experiment_runs (run_id, experiment_id, status, started_at, random_seed,
               dataset_hashes) VALUES (%s,%s,'running',%s,%s,%s)""",
        (run_id, experiment_id, started_at, random_seed, dataset_hashes),
    )


def _finite(v: float | None) -> float | None:
    return v if v is not None and math.isfinite(v) else None


def finish_run(
    conn: Conn,
    result: ExperimentResult,
    metrics: list[MetricRow],
    *,
    duration_ms: int,
    results_hash: str | None,
) -> None:
    """Finish a running run exactly once (completed or failed) and store its metrics."""
    p = to_payload(result)
    updated = conn.execute(
        """UPDATE experiment_runs SET status=%s, result_id=%s, finished_at=%s, duration_ms=%s,
               code_commit=%s, sample_size=%s, results_hash=%s, error=%s, payload=%s
           WHERE run_id=%s AND status='running' RETURNING run_id""",
        (
            p["status"],
            p["result_id"],
            p["finished_at"],
            duration_ms,
            p["code_commit"],
            p["sample_size"],
            results_hash,
            p["error"],
            Jsonb(p),
            p["run_id"],
        ),
    ).fetchone()
    if updated is None:
        raise ResearchStateError(f"run {p['run_id']} is not running")
    seen: set[tuple[str, int, str]] = set()
    rows = []
    for m in metrics:
        key = (m.metric, m.horizon_bars, m.group)
        if key in seen:
            raise ResearchStateError(f"duplicate metric {key}")
        seen.add(key)
        rows.append((p["run_id"], m.metric, m.horizon_bars, m.group, _finite(m.value)))
    if rows:
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO experiment_metrics (run_id, metric, horizon_bars, grp, value)
                   VALUES (%s,%s,%s,%s,%s)""",
                rows,
            )
    contract_store.publish(conn, result)


def get_result(conn: Conn, result_id: str) -> ExperimentResult | None:
    row = conn.execute(
        "SELECT payload FROM experiment_runs WHERE result_id=%s", (result_id,)
    ).fetchone()
    return None if row is None else from_payload(ExperimentResult, row["payload"])


def results_for(conn: Conn, experiment_id: str) -> list[ExperimentResult]:
    rows = conn.execute(
        """SELECT payload FROM experiment_runs WHERE experiment_id=%s AND status <> 'running'
           ORDER BY started_at, seq""",
        (experiment_id,),
    ).fetchall()
    return [from_payload(ExperimentResult, r["payload"]) for r in rows]


def run_info(conn: Conn, run_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        """SELECT run_id, experiment_id, result_id, status, started_at, finished_at, duration_ms,
               code_commit, random_seed, dataset_hashes, sample_size, results_hash, error
           FROM experiment_runs WHERE run_id=%s""",
        (run_id,),
    ).fetchone()
    return None if row is None else dict(row)


def metrics_for(conn: Conn, run_id: str) -> list[MetricRow]:
    rows = conn.execute(
        """SELECT metric, horizon_bars, grp, value FROM experiment_metrics WHERE run_id=%s
           ORDER BY horizon_bars, metric, grp""",
        (run_id,),
    ).fetchall()
    return [MetricRow(r["metric"], r["horizon_bars"], r["grp"], r["value"]) for r in rows]


# ------------------------------------------------------------------------------- critiques
def store_critique(conn: Conn, critique: ResearchCritique) -> bool:
    p = to_payload(critique)
    blocking = sum(1 for i in p["issues"] if i["severity"] == "blocking")
    row = conn.execute(
        """INSERT INTO research_critiques (critique_id, target_type, target_id, critic, overall,
               blocking_count, review_status, ai_output_id, payload)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (critique_id) DO NOTHING
           RETURNING critique_id""",
        (
            p["critique_id"],
            p["target_type"],
            p["target_id"],
            p["critic"],
            p["overall"],
            blocking,
            p["review_status"],
            p["ai_output_id"],
            Jsonb(p),
        ),
    ).fetchone()
    contract_store.publish(conn, critique)
    return row is not None


def critiques_for(conn: Conn, target_type: str, target_id: str) -> list[ResearchCritique]:
    rows = conn.execute(
        """SELECT payload FROM research_critiques WHERE target_type=%s AND target_id=%s
           ORDER BY created_at, seq""",
        (target_type, target_id),
    ).fetchall()
    return [from_payload(ResearchCritique, r["payload"]) for r in rows]


# -------------------------------------------------------------------------------- findings
def store_finding(conn: Conn, finding: ResearchFinding) -> None:
    p = to_payload(finding)
    conn.execute(
        """INSERT INTO research_findings (finding_id, hypothesis_id, conclusion, evidence_type,
               decided_by_type, decided_by_id, result_ids, critique_ids, review_status, payload)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            p["finding_id"],
            p["hypothesis_id"],
            p["conclusion"],
            p["evidence_type"],
            p["decided_by"]["type"],
            p["decided_by"]["id"],
            p["experiment_result_ids"],
            p["critique_ids"],
            p["review_status"],
            Jsonb(p),
        ),
    )
    contract_store.publish(conn, finding)


def get_finding(conn: Conn, finding_id: str) -> ResearchFinding | None:
    row = conn.execute(
        "SELECT payload FROM research_findings WHERE finding_id=%s", (finding_id,)
    ).fetchone()
    return None if row is None else from_payload(ResearchFinding, row["payload"])


def findings_for(conn: Conn, hypothesis_id: str) -> list[ResearchFinding]:
    rows = conn.execute(
        "SELECT payload FROM research_findings WHERE hypothesis_id=%s ORDER BY created_at, seq",
        (hypothesis_id,),
    ).fetchall()
    return [from_payload(ResearchFinding, r["payload"]) for r in rows]


# ------------------------------------------------------------------------------- artifacts
def store_artifact(
    conn: Conn,
    *,
    owner_type: str,
    owner_id: str,
    kind: str,
    content: str,
    media_type: str = "text/markdown",
) -> str:
    """Store an artifact (content-addressed, idempotent). Returns its id."""
    digest = sha256_bytes(content.encode())
    artifact_id = deterministic_id("art", owner_type, owner_id, kind, digest)
    conn.execute(
        """INSERT INTO research_artifacts (artifact_id, owner_type, owner_id, kind, media_type,
               content, content_hash) VALUES (%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (artifact_id) DO NOTHING""",
        (artifact_id, owner_type, owner_id, kind, media_type, content, digest),
    )
    return artifact_id


# ---------------------------------------------------------------------------------- search
def search(
    conn: Conn,
    *,
    tag: str | None = None,
    status: str | None = None,
    text: str | None = None,
    feature: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """What was tested / what failed / what survived.

    ``status``: a hypothesis stage (``accepted``, ``rejected``, ``inconclusive``, ``proposed``,
    ...), ``failed`` (has failed runs) or ``tested`` (has completed runs). ``feature``: a feature
    name or ``name@version`` used by the hypothesis or any of its experiments."""
    where: list[str] = []
    params: list[Any] = []
    if tag:
        where.append("(%s = ANY(h.tags) OR %s = ANY(q.tags))")
        params += [tag, tag]
    if status == "failed":
        where.append("COALESCE(r.failed, 0) > 0")
    elif status == "tested":
        where.append("COALESCE(r.completed, 0) > 0")
    elif status:
        where.append("h.stage = %s")
        params.append(status)
    if text:
        like = f"%{text}%"
        where.append(
            "(h.statement ILIKE %s OR q.title ILIKE %s OR q.description ILIKE %s "
            "OR COALESCE(q.observation, '') ILIKE %s OR COALESCE(f.summary, '') ILIKE %s)"
        )
        params += [like] * 5
    if feature:
        pattern = feature if "@" in feature else f"{feature}@%"
        where.append(
            "(EXISTS (SELECT 1 FROM unnest(h.feature_refs) x WHERE x LIKE %s) OR EXISTS ("
            "SELECT 1 FROM experiments e2, unnest(e2.feature_refs) y "
            "WHERE e2.hypothesis_id = h.hypothesis_id AND y LIKE %s))"
        )
        params += [pattern, pattern]
    sql = f"""
        SELECT h.hypothesis_id, h.statement, h.stage, h.origin, h.review_status, h.tags,
               q.question_id, q.title AS question_title,
               COALESCE(e.n, 0) AS experiments, COALESCE(r.completed, 0) AS runs_completed,
               COALESCE(r.failed, 0) AS runs_failed,
               f.finding_id, f.conclusion, f.decided_by, f.summary
        FROM hypotheses h
        JOIN research_questions q ON q.question_id = h.question_id
        LEFT JOIN (SELECT hypothesis_id, count(*) AS n FROM experiments GROUP BY 1) e
               ON e.hypothesis_id = h.hypothesis_id
        LEFT JOIN (SELECT ex.hypothesis_id,
                          count(*) FILTER (WHERE er.status = 'completed') AS completed,
                          count(*) FILTER (WHERE er.status = 'failed') AS failed
                   FROM experiment_runs er JOIN experiments ex USING (experiment_id)
                   GROUP BY 1) r ON r.hypothesis_id = h.hypothesis_id
        LEFT JOIN LATERAL (
            SELECT finding_id, conclusion, decided_by_type || ':' || decided_by_id AS decided_by,
                   payload->>'summary' AS summary
            FROM research_findings rf WHERE rf.hypothesis_id = h.hypothesis_id
            ORDER BY created_at DESC, seq DESC LIMIT 1) f ON TRUE
        {"WHERE " + " AND ".join(where) if where else ""}
        ORDER BY h.updated_at DESC, h.hypothesis_id
        LIMIT %s"""
    params.append(limit)
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def data_quality_status(conn: Conn, dataset_id: str, version: int) -> list[dict[str, Any]]:
    """Engine 01 data-quality reports registered for a dataset version (if any)."""
    rows = conn.execute(
        """SELECT report_id, status, time_start, time_end, payload FROM data_quality_reports
           WHERE dataset_id=%s AND dataset_version=%s ORDER BY checked_at DESC""",
        (dataset_id, version),
    ).fetchall()
    return [dict(r) for r in rows]

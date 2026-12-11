"""Builders turning human-written specs (JSON files / CLI arguments) into validated contracts.

Identifiers are deterministic functions of the content, so re-submitting the same spec is
idempotent and a changed experiment spec gets a *new* experiment id (it never overwrites the
pre-registered one).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from quantlab.common.datasets import DatasetStore
from quantlab.common.hashing import deterministic_id
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import to_iso_z
from quantlab.contracts import from_payload
from quantlab.contracts.generated.experiment_definition_schema import ExperimentDefinition
from quantlab.contracts.generated.hypothesis_schema import Hypothesis
from quantlab.contracts.generated.research_question_schema import ResearchQuestion
from quantlab.research.data import resolve_dataset_refs
from quantlab.research.repository import Conn
from quantlab.research.runner import CODE_REF, PRODUCER, PRODUCER_VERSION

DEFAULT_ANALYSIS: dict[str, Any] = {
    "split_by": ["year"],
    "n_bootstrap": 2000,
    "ci_level": 0.95,
    "min_sample_size": 30,
}


def make_question(
    *,
    title: str,
    description: str,
    observation: str | None,
    tags: list[str],
    priority: str = "medium",
    created_at: datetime,
) -> ResearchQuestion:
    return from_payload(
        ResearchQuestion,
        {
            "schema_version": "1.0.0",
            "question_id": deterministic_id("rq", title.strip(), (observation or "").strip()),
            "title": title.strip(),
            "description": description,
            "observation": observation,
            "status": "open",
            "priority": priority,
            "tags": sorted(set(tags)),
            "origin": "human",
            "ai_output_id": None,
            "review_status": "reviewed",
            "provenance": provenance(PRODUCER, PRODUCER_VERSION, created_at=created_at),
        },
    )


def hypothesis_from_spec(spec: dict[str, Any], *, created_at: datetime) -> Hypothesis:
    """Spec keys: ``question_id, statement, null_hypothesis, alternative_hypothesis, variables,
    horizons, expected_direction, falsification_criteria`` (+ optional ``hypothesis_id``).
    Human-written hypotheses are ``origin='human'``, ``review_status='reviewed'``."""
    body = {
        k: spec[k]
        for k in (
            "question_id",
            "statement",
            "null_hypothesis",
            "alternative_hypothesis",
            "variables",
            "horizons",
            "expected_direction",
            "falsification_criteria",
        )
    }
    hid = spec.get("hypothesis_id") or deterministic_id("hyp", body["question_id"], body)
    return from_payload(
        Hypothesis,
        {
            "schema_version": "1.0.0",
            "hypothesis_id": hid,
            **body,
            "status": "proposed",
            "origin": "human",
            "ai_output_id": None,
            "review_status": "reviewed",
            "provenance": provenance(PRODUCER, PRODUCER_VERSION, created_at=created_at),
        },
    )


EXPERIMENT_FIELDS = (
    "hypothesis_id",
    "method",
    "instrument",
    "timeframe",
    "time_range",
    "feature_refs",
    "condition",
    "label_definition",
    "horizons_bars",
    "baseline",
    "statistical_test",
    "overlap_handling",
    "random_seed",
)


def experiment_from_spec(
    conn: Conn, store: DatasetStore, spec: dict[str, Any], *, created_at: datetime
) -> ExperimentDefinition:
    """Spec = ExperimentDefinition fields; ``datasets`` may be ``'id'``/``'id@version'``
    strings (pinned to the latest version now), ``analysis`` gets defaults, ``experiment_id``
    defaults to a hash of the content."""
    body: dict[str, Any] = {k: spec[k] for k in EXPERIMENT_FIELDS}
    body["datasets"] = resolve_dataset_refs(conn, store, list(spec["datasets"]))
    analysis = {**DEFAULT_ANALYSIS, **(spec.get("analysis") or {})}
    if "decision_rule" not in analysis:
        analysis["decision_rule"] = {
            "primary_horizons": list(body["horizons_bars"]),
            "min_effect_size": 0.0,
            "min_sign_consistency": 0.5,
        }
    body["analysis"] = analysis
    body["code_ref"] = spec.get("code_ref", CODE_REF)
    for key in ("start", "end"):
        v = body["time_range"][key]
        if isinstance(v, datetime):
            body["time_range"][key] = to_iso_z(v)
    eid = spec.get("experiment_id") or deterministic_id("exp", body)
    return from_payload(
        ExperimentDefinition,
        {
            "schema_version": "1.0.0",
            "experiment_id": eid,
            **body,
            "provenance": provenance(
                PRODUCER,
                PRODUCER_VERSION,
                sources=[
                    {
                        "kind": "dataset",
                        "ref": f"{d['dataset_id']}@{d['dataset_version']}",
                        "content_hash": d["content_hash"],
                    }
                    for d in body["datasets"]
                ],
                created_at=created_at,
                notes="pre-registered before running",
            ),
        },
    )

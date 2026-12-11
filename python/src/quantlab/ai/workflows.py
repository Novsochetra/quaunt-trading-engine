"""AI agent workflows (master plan §15): prompt + input assembly + output schema + guardrails +
persistence.

Each workflow returns a :class:`WorkflowResult` holding the :class:`AIOutputRecord` (always
created, also when guardrails reject the output) and draft contracts (only when guardrails
pass). Draft contracts always carry ``review_status='draft'`` / ``origin='ai'``; a guardrail
failure produces a ``rejected`` record and no drafts. Nothing here executes model-drafted code,
places orders, changes risk results or approves anything.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import psycopg
from pydantic import BaseModel

from quantlab.ai import guardrails as g
from quantlab.ai.guardrails import GuardrailReport, InputDocument, Violation
from quantlab.ai.inputs import BriefInputs, contract_document, schema_definitions, text_document
from quantlab.ai.prompts import PromptContext, PromptRegistry, PromptTemplate, render_user_message
from quantlab.ai.providers import LLMProvider, LLMRequest
from quantlab.ai.store import save_output
from quantlab.common.hashing import deterministic_id, new_id, sha256_bytes
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import ensure_utc, system_clock, to_iso_z
from quantlab.contracts import ContractValidationError, contract_name_of, to_payload
from quantlab.contracts.generated.ai_output_record_schema import AIOutputRecord
from quantlab.contracts.generated.event_impact_assessment_schema import EventImpactAssessment
from quantlab.contracts.generated.experiment_definition_schema import ExperimentDefinition
from quantlab.contracts.generated.experiment_result_schema import ExperimentResult
from quantlab.contracts.generated.feature_definition_schema import FeatureDefinition
from quantlab.contracts.generated.hypothesis_schema import Hypothesis
from quantlab.contracts.generated.news_event_schema import NewsEvent
from quantlab.contracts.generated.research_critique_schema import ResearchCritique
from quantlab.contracts.generated.research_finding_schema import ResearchFinding
from quantlab.contracts.generated.research_question_schema import ResearchQuestion
from quantlab.contracts.generated.risk_assessment_schema import RiskAssessment
from quantlab.contracts.generated.validation_report_schema import ValidationReport

PRODUCER_VERSION = "1.0.0"
UNCALIBRATED_NOTE = "AI draft for human review; LLM confidence scores are uncalibrated."

# --------------------------------------------------------------------------- output schemas

_STR = {"type": "string", "minLength": 1}
_UNIT = {"type": "number", "minimum": 0, "maximum": 1}
_CITATIONS = {"type": "array", "items": {"type": "string", "minLength": 1}}


def _obj(props: dict[str, Any], required: Sequence[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(required if required is not None else props),
        "properties": props,
    }


NEWS_ANALYST_SCHEMA = _obj(
    {
        "assessments": {
            "type": "array",
            "minItems": 1,
            "items": _obj(
                {
                    "event_id": _STR,
                    "summary": _STR,
                    "uncertainty_notes": _STR,
                    "novelty": _UNIT,
                    "btc_relevance": _UNIT,
                    "transmission_mechanism": _STR,
                    "direction_hypothesis": {
                        "type": "string",
                        "enum": ["bullish", "bearish", "ambiguous", "none"],
                    },
                    "uncertainty": {"type": "string", "enum": ["low", "medium", "high"]},
                    "confidence_score": _UNIT,
                    "affected_markets": {"type": "array", "items": {"type": "string"}},
                    "citations": {**_CITATIONS, "minItems": 1},
                }
            ),
        }
    }
)

QUANT_RESEARCHER_SCHEMA = _obj(
    {
        "questions": {
            "type": "array",
            "minItems": 1,
            "items": _obj(
                {
                    "title": _STR,
                    "description": _STR,
                    "observation": {"type": ["string", "null"]},
                    "priority": {"type": "string", "enum": ["low", "medium", "high"]},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "citations": _CITATIONS,
                }
            ),
        },
        "hypotheses": {
            "type": "array",
            "minItems": 1,
            "items": _obj(
                {
                    "question_index": {"type": "integer", "minimum": 0},
                    "statement": _STR,
                    "null_hypothesis": _STR,
                    "alternative_hypothesis": _STR,
                    "variables": {
                        "type": "array",
                        "minItems": 1,
                        "items": _obj(
                            {
                                "name": _STR,
                                "definition": _STR,
                                "feature_ref": {"type": ["string", "null"]},
                            }
                        ),
                    },
                    "horizons": {"type": "array", "minItems": 1, "items": _STR},
                    "expected_direction": {
                        "type": "string",
                        "enum": ["positive", "negative", "two_sided"],
                    },
                    "falsification_criteria": _STR,
                    "proposed_test": _STR,
                    "citations": _CITATIONS,
                }
            ),
        },
        "experiment_code_draft": {
            "anyOf": [
                {"type": "null"},
                _obj(
                    {
                        "language": {"type": "string", "enum": ["python"]},
                        "description": _STR,
                        "code": _STR,
                    }
                ),
            ]
        },
    }
)

_CRITIQUE_CATEGORIES = [
    "leakage",
    "lookahead",
    "confounder",
    "multiple_testing",
    "sample_size",
    "overfitting",
    "overlapping_samples",
    "data_quality",
    "regime_dependence",
    "alternative_explanation",
    "causality_claim",
    "other",
]

RESEARCH_CRITIC_SCHEMA = _obj(
    {
        "target_id": _STR,
        "checklist": _obj(
            {
                "leakage": _STR,
                "confounders": _STR,
                "multiple_testing": _STR,
                "alternative_explanations": _STR,
            }
        ),
        "issues": {
            "type": "array",
            "items": _obj(
                {
                    "category": {"type": "string", "enum": _CRITIQUE_CATEGORIES},
                    "severity": {
                        "type": "string",
                        "enum": ["info", "minor", "major", "blocking"],
                    },
                    "description": _STR,
                    "suggested_check": {"type": ["string", "null"]},
                    "citations": _CITATIONS,
                    "test_refs": {"type": "array", "items": _STR},
                }
            ),
        },
        "overall": {
            "type": "string",
            "enum": ["no_blocking_issues", "needs_revision", "blocking"],
        },
        "summary": _STR,
    }
)

MARKET_REPORT_SCHEMA = _obj(
    {
        "title": _STR,
        "sections": {
            "type": "array",
            "minItems": 1,
            "items": _obj({"heading": _STR, "body": _STR, "citations": _CITATIONS}),
        },
        "figures": {
            "type": "array",
            "items": _obj(
                {
                    "figure_id": _STR,
                    "label": _STR,
                    "value": {"type": "number"},
                    "unit": {"type": "string"},
                    "source_id": _STR,
                    "json_pointer": {"type": "string", "pattern": "^(/[^/]*)*$"},
                }
            ),
        },
        "data_gaps": {"type": "array", "items": _STR},
    }
)

RISK_ANALYST_SCHEMA = _obj(
    {
        "subject_id": _STR,
        "explanation": _STR,
        "concerns": {
            "type": "array",
            "items": _obj(
                {
                    "description": _STR,
                    "severity": {"type": "string", "enum": ["info", "minor", "major"]},
                    "citations": _CITATIONS,
                }
            ),
        },
        "questions_for_reviewer": {"type": "array", "items": _STR},
    }
)


# --------------------------------------------------------------------------- engine


@dataclass
class WorkflowResult:
    record: AIOutputRecord
    drafts: list[BaseModel]
    guardrails: GuardrailReport
    artifacts: dict[str, str] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.guardrails.passed


Checker = Callable[[dict[str, Any], GuardrailReport], None]
Builder = Callable[[dict[str, Any], str, dict[str, Any]], tuple[list[BaseModel], dict[str, str]]]


@dataclass(frozen=True)
class _Spec:
    workflow: str
    prompt_id: str
    task_type: str
    output_contract: str | None
    output_schema: dict[str, Any]
    task: str
    documents: list[InputDocument]
    feature_definitions: Sequence[dict[str, Any]] = ()
    prior_findings: Sequence[dict[str, Any]] = ()
    dataset_refs: Sequence[dict[str, Any]] = ()
    constraints: Sequence[str] = ()


@dataclass
class AIRunner:
    """Shared dependencies for running workflows."""

    provider: LLMProvider
    registry: PromptRegistry = field(default_factory=PromptRegistry)
    conn: psycopg.Connection[Any] | None = None
    clock: Callable[[], datetime] = system_clock
    prompt_versions: dict[str, int] = field(default_factory=dict)

    def template(self, prompt_id: str) -> PromptTemplate:
        return self.registry.get(prompt_id, self.prompt_versions.get(prompt_id))

    def run(self, spec: _Spec, check: Checker, build: Builder) -> WorkflowResult:
        template = self.template(spec.prompt_id)
        if template.task_type != spec.task_type:
            raise ValueError(f"prompt {template.key} is for {template.task_type}")
        ctx = PromptContext(
            task=spec.task,
            documents=spec.documents,
            output_schema=spec.output_schema,
            dataset_refs=spec.dataset_refs,
            schema_definitions=schema_definitions(spec.documents),
            feature_definitions=spec.feature_definitions,
            prior_findings=spec.prior_findings,
            constraints=spec.constraints,
        )
        user = render_user_message(ctx)
        response = self.provider.complete(
            LLMRequest(
                system=template.body,
                user=user,
                output_schema=spec.output_schema,
                task=spec.task_type,
            )
        )
        report = GuardrailReport()
        report.extend(g.detect_injection(spec.documents))
        output = response.output
        if output is None:
            report.extend([Violation("schema_invalid", "model output is not a JSON object")])
        else:
            report.extend(g.detect_escalation(output))
            schema_errors = g.validate_output_schema(output, spec.output_schema)
            report.extend(schema_errors)
            if not schema_errors:
                check(output, report)

        output_id = new_id("aio")
        now = ensure_utc(self.clock())
        prov = provenance(
            f"ai.{spec.workflow}",
            PRODUCER_VERSION,
            sources=[d.source_ref() for d in spec.documents]
            + [{"kind": "ai_output", "ref": output_id}],
            created_at=now,
            notes=UNCALIBRATED_NOTE,
        )
        drafts: list[BaseModel] = []
        artifacts: dict[str, str] = {}
        if report.passed and output is not None:
            try:
                drafts, artifacts = build(output, output_id, prov)
                for d in drafts:
                    to_payload(d)
            except (ContractValidationError, ValueError) as exc:
                drafts, artifacts = [], {}
                report.extend([Violation("draft_contract_invalid", str(exc)[:500])])

        status = "draft" if report.passed else "rejected"
        record = AIOutputRecord.model_validate(
            {
                "output_id": output_id,
                "provider": response.provider,
                "model": response.model,
                "task_type": spec.task_type,
                "prompt_id": template.prompt_id,
                "prompt_version": template.version,
                "input_refs": [d.source_ref() for d in spec.documents],
                "output": {
                    "result": output,
                    "raw_text": None if output is not None else response.raw_text[:20000],
                    "guardrails": report.to_dict(),
                    "drafts": [
                        {"contract": contract_name_of(d), "payload": to_payload(d)} for d in drafts
                    ],
                    "artifacts": artifacts,
                    "prompt": {
                        "prompt_id": template.prompt_id,
                        "prompt_version": template.version,
                        "content_sha256": template.content_sha256,
                        "rendered_sha256": sha256_bytes(
                            (template.body + "\n\x00\n" + user).encode()
                        ),
                    },
                    "stop_reason": response.stop_reason,
                    "request_id": response.request_id,
                },
                "output_contract": spec.output_contract,
                "status": status,
                "created_at": to_iso_z(now),
                "reviewed_by": None,
                "reviewed_at": None,
                "review_notes": None
                if report.passed
                else "Automatically rejected by guardrails: "
                + ", ".join(sorted({v.code for v in report.errors})),
                "token_usage": {
                    "input_tokens": response.input_tokens,
                    "output_tokens": response.output_tokens,
                },
                "provenance": prov,
            }
        )
        if self.conn is not None:
            save_output(self.conn, record, drafts, template)
        return WorkflowResult(record, drafts, report, artifacts)


def _cited(
    items: Sequence[dict[str, Any]], base: str, key: str = "citations"
) -> list[tuple[str, str]]:
    return [(f"{base}/{i}/{key}", ref) for i, item in enumerate(items) for ref in item.get(key, [])]


def _texts(obj: Any, base: str, keys: Sequence[str]) -> list[tuple[str, str]]:
    return [
        (f"{base}/{k}", obj[k])
        for k in keys
        if isinstance(obj, dict) and isinstance(obj.get(k), str)
    ]


def _common_text_checks(
    texts: list[tuple[str, str]],
    report: GuardrailReport,
    docs: Sequence[InputDocument],
    *,
    numeric: bool,
    referenced_tests: Sequence[str] = (),
    extra_dates: set[str] | None = None,
) -> None:
    allowed = g.allowed_sources(docs)
    report.extend(g.detect_forbidden_actions(texts))
    report.extend(g.check_text_urls(texts, allowed))
    report.extend(g.check_significance_claims(texts, referenced_tests=referenced_tests))
    if numeric:
        report.extend(
            g.check_numeric_traceability(
                texts,
                g.collect_input_numbers(docs),
                g.collect_input_dates(docs) | (extra_dates or set()),
            )
        )


# --------------------------------------------------------------------------- News Analyst


def news_analyst(runner: AIRunner, events: Sequence[NewsEvent]) -> WorkflowResult:
    """Summarize sourced events with explicit uncertainty; draft EventImpactAssessments."""
    if not events:
        raise ValueError("news_analyst requires at least one NewsEvent")
    docs = [contract_document(e) for e in events]
    by_id = {e.event_id: e for e in events}

    def check(out: dict[str, Any], report: GuardrailReport) -> None:
        items: list[dict[str, Any]] = out["assessments"]
        allowed = g.allowed_sources(docs)
        report.extend(g.check_citations(_cited(items, "/assessments"), allowed))
        seen: set[str] = set()
        texts: list[tuple[str, str]] = []
        for i, item in enumerate(items):
            base = f"/assessments/{i}"
            eid = item["event_id"]
            if eid not in by_id:
                report.extend([Violation("fabricated_citation", f"unknown event_id '{eid}'", base)])
                continue
            if eid in seen:
                report.extend([Violation("duplicate_assessment", f"{eid} assessed twice", base)])
            seen.add(eid)
            item_texts = _texts(
                item, base, ["summary", "uncertainty_notes", "transmission_mechanism"]
            )
            texts.extend(item_texts)
            status = by_id[eid].verification_status
            for path, text in item_texts:
                if not path.endswith("uncertainty_notes"):
                    report.extend(g.check_unverified_as_fact(text, status, path))
        for eid in sorted(set(by_id) - seen):
            report.extend(
                [Violation("missing_assessment", f"no assessment for {eid}", "", "warning")]
            )
        _common_text_checks(texts, report, docs, numeric=True)

    def build(
        out: dict[str, Any], output_id: str, prov: dict[str, Any]
    ) -> tuple[list[BaseModel], dict[str, str]]:
        drafts: list[BaseModel] = []
        for item in out["assessments"]:
            drafts.append(
                EventImpactAssessment.model_validate(
                    {
                        "assessment_id": deterministic_id("eia", output_id, item["event_id"]),
                        "event_id": item["event_id"],
                        "is_hypothesis": True,
                        "novelty": item["novelty"],
                        "btc_relevance": item["btc_relevance"],
                        "transmission_mechanism": item["transmission_mechanism"],
                        "direction_hypothesis": item["direction_hypothesis"],
                        "uncertainty": item["uncertainty"],
                        "confidence_score": item["confidence_score"],
                        "confidence_calibrated": False,
                        "affected_markets": item["affected_markets"],
                        "ai_output_id": output_id,
                        "review_status": "draft",
                        "provenance": prov,
                    }
                )
            )
        return drafts, {}

    spec = _Spec(
        workflow="news_analyst",
        prompt_id="news_analyst",
        task_type="event_impact",
        output_contract="EventImpactAssessment",
        output_schema=NEWS_ANALYST_SCHEMA,
        task=(
            "For each input NewsEvent: summarize what the sources report, state what is "
            "uncertain or unverified, and propose a research HYPOTHESIS about its potential "
            "BTC impact (novelty, relevance, transmission mechanism, direction, uncertainty, "
            "uncalibrated confidence, affected markets)."
        ),
        documents=docs,
    )
    return runner.run(spec, check, build)


# --------------------------------------------------------------------------- Quant Researcher


def _norm(text: str) -> str:
    return re.sub(r"\W+", " ", text).strip().lower()


def quant_researcher(
    runner: AIRunner,
    observation: str,
    *,
    feature_definitions: Sequence[FeatureDefinition] = (),
    prior_findings: Sequence[ResearchFinding] = (),
    context: Sequence[BaseModel] = (),
    dataset_refs: Sequence[dict[str, Any]] = (),
) -> WorkflowResult:
    """Propose ResearchQuestion/Hypothesis drafts and (optionally) draft experiment code text.

    Drafted code is stored as a text artifact for human review and is never executed.
    """
    if not observation.strip():
        raise ValueError("observation is required")
    docs = [text_document("observation", observation)]
    docs += [contract_document(m) for m in (*prior_findings, *context)]
    features = {f"{f.name}@{f.version}" for f in feature_definitions}

    def check(out: dict[str, Any], report: GuardrailReport) -> None:
        allowed = g.allowed_sources(docs)
        questions, hyps = out["questions"], out["hypotheses"]
        report.extend(g.check_citations(_cited(questions, "/questions"), allowed))
        report.extend(g.check_citations(_cited(hyps, "/hypotheses"), allowed))
        texts: list[tuple[str, str]] = []
        for i, q in enumerate(questions):
            texts += _texts(q, f"/questions/{i}", ["title", "description", "observation"])
        for i, h in enumerate(hyps):
            base = f"/hypotheses/{i}"
            if h["question_index"] >= len(questions):
                report.extend([Violation("invalid_reference", "question_index out of range", base)])
            if _norm(h["null_hypothesis"]) == _norm(h["alternative_hypothesis"]):
                report.extend(
                    [Violation("not_falsifiable", "null and alternative are identical", base)]
                )
            for j, var in enumerate(h["variables"]):
                ref = var["feature_ref"]
                if ref is not None and ref not in features:
                    report.extend(
                        [
                            Violation(
                                "unknown_feature",
                                f"feature_ref '{ref}' is not a provided feature definition",
                                f"{base}/variables/{j}/feature_ref",
                            )
                        ]
                    )
            texts += _texts(
                h,
                base,
                [
                    "statement",
                    "null_hypothesis",
                    "alternative_hypothesis",
                    "falsification_criteria",
                    "proposed_test",
                ],
            )
        # Proposals may introduce design parameters (thresholds, horizons): no numeric check.
        _common_text_checks(texts, report, docs, numeric=False)
        code = out.get("experiment_code_draft")
        if code:
            report.extend(g.scan_code_draft(code["code"], "/experiment_code_draft/code"))

    def build(
        out: dict[str, Any], output_id: str, prov: dict[str, Any]
    ) -> tuple[list[BaseModel], dict[str, str]]:
        questions = [
            ResearchQuestion.model_validate(
                {
                    "question_id": deterministic_id("rq", output_id, i),
                    "title": q["title"],
                    "description": q["description"],
                    "observation": q["observation"] or observation,
                    "status": "open",
                    "priority": q["priority"],
                    "tags": [*q["tags"], "ai_proposed"],
                    "origin": "ai",
                    "ai_output_id": output_id,
                    "review_status": "draft",
                    "provenance": prov,
                }
            )
            for i, q in enumerate(out["questions"])
        ]
        hyps = [
            Hypothesis.model_validate(
                {
                    "hypothesis_id": deterministic_id("hyp", output_id, i),
                    "question_id": questions[h["question_index"]].question_id,
                    "statement": h["statement"],
                    "null_hypothesis": h["null_hypothesis"],
                    "alternative_hypothesis": h["alternative_hypothesis"],
                    "variables": h["variables"],
                    "horizons": h["horizons"],
                    "expected_direction": h["expected_direction"],
                    "falsification_criteria": h["falsification_criteria"],
                    "status": "proposed",
                    "origin": "ai",
                    "ai_output_id": output_id,
                    "review_status": "draft",
                    "provenance": prov,
                }
            )
            for i, h in enumerate(out["hypotheses"])
        ]
        artifacts: dict[str, str] = {}
        code = out.get("experiment_code_draft")
        if code:
            artifacts["experiment_code_draft.py"] = (
                f"# DRAFT experiment code proposed by AI output {output_id}.\n"
                "# NOT EXECUTED. Requires human review, tests and reproducibility checks\n"
                "# before it may enter the research codebase.\n"
                f"# {code['description']}\n\n{code['code']}\n"
            )
        return [*questions, *hyps], artifacts

    spec = _Spec(
        workflow="quant_researcher",
        prompt_id="quant_researcher",
        task_type="propose_hypothesis",
        output_contract="Hypothesis",
        output_schema=QUANT_RESEARCHER_SCHEMA,
        task=(
            "Turn the observation into research questions and falsifiable, measurable "
            "hypotheses (null and alternative hypotheses, precisely defined variables using "
            "the provided feature definitions where possible, horizons, falsification "
            "criteria, proposed statistical test). Optionally draft experiment code for human "
            "review."
        ),
        documents=docs,
        feature_definitions=[to_payload(f) for f in feature_definitions],
        prior_findings=[
            {
                "finding_id": f.finding_id,
                "hypothesis_id": f.hypothesis_id,
                "conclusion": f.conclusion,
                "summary": f.summary,
                "limitations": f.limitations,
            }
            for f in prior_findings
        ],
        dataset_refs=dataset_refs,
    )
    return runner.run(spec, check, build)


# --------------------------------------------------------------------------- Research Critic

_TARGET_TYPES: dict[type[BaseModel], tuple[str, str]] = {
    Hypothesis: ("hypothesis", "hypothesis_id"),
    ExperimentDefinition: ("experiment", "experiment_id"),
    ExperimentResult: ("result", "result_id"),
    ResearchFinding: ("finding", "finding_id"),
}


def research_critic(
    runner: AIRunner, target: BaseModel, *, supporting: Sequence[BaseModel] = ()
) -> WorkflowResult:
    """AI critique targeting leakage, confounders, multiple testing and alternative
    explanations. Produces a ResearchCritique draft (critic='ai')."""
    if type(target) not in _TARGET_TYPES:
        raise TypeError(f"cannot critique {type(target).__name__}")
    target_type, id_field = _TARGET_TYPES[type(target)]
    target_id = str(getattr(target, id_field))
    docs = [contract_document(target)] + [contract_document(m) for m in supporting]
    known_tests: set[str] = set()
    for m in (target, *supporting):
        if isinstance(m, ExperimentResult):
            for i, t in enumerate(m.tests):
                known_tests.update({f"{m.result_id}#{t.name}", f"{m.result_id}#{i}"})

    def check(out: dict[str, Any], report: GuardrailReport) -> None:
        allowed = g.allowed_sources(docs)
        issues = out["issues"]
        if out["target_id"] != target_id:
            report.extend([Violation("target_mismatch", "critique targets another record")])
        report.extend(g.check_citations(_cited(issues, "/issues"), allowed))
        refs = _cited(issues, "/issues", "test_refs")
        report.extend(
            Violation("fabricated_citation", f"test '{r}' is not in the input results", p)
            for p, r in refs
            if r not in known_tests
        )
        valid_refs = [r for _, r in refs if r in known_tests]
        if out["overall"] == "no_blocking_issues" and any(
            i["severity"] == "blocking" for i in issues
        ):
            report.extend(
                [Violation("inconsistent_overall", "blocking issue but overall is no_blocking")]
            )
        texts = _texts(out, "", ["summary"])
        texts += _texts(
            out["checklist"],
            "/checklist",
            ["leakage", "confounders", "multiple_testing", "alternative_explanations"],
        )
        for i, issue in enumerate(issues):
            texts += _texts(issue, f"/issues/{i}", ["description", "suggested_check"])
        _common_text_checks(texts, report, docs, numeric=True, referenced_tests=valid_refs)

    def build(
        out: dict[str, Any], output_id: str, prov: dict[str, Any]
    ) -> tuple[list[BaseModel], dict[str, str]]:
        critique = ResearchCritique.model_validate(
            {
                "critique_id": deterministic_id("crit", output_id, target_id),
                "target_type": target_type,
                "target_id": target_id,
                "issues": [
                    {
                        "category": i["category"],
                        "severity": i["severity"],
                        "description": i["description"],
                        "suggested_check": i["suggested_check"],
                    }
                    for i in out["issues"]
                ],
                "overall": out["overall"],
                "critic": "ai",
                "ai_output_id": output_id,
                "review_status": "draft",
                "provenance": prov,
            }
        )
        return [critique], {}

    spec = _Spec(
        workflow="research_critic",
        prompt_id="research_critic",
        task_type="research_critique",
        output_contract="ResearchCritique",
        output_schema=RESEARCH_CRITIC_SCHEMA,
        task=(
            f"Critique {target_type} '{target_id}'. Always assess look-ahead/leakage, "
            "confounders, multiple testing and alternative explanations; also consider sample "
            "size, overlapping samples, regime dependence, data quality and causality claims. "
            "Reference specific tests as '<result_id>#<test name>'."
        ),
        documents=docs,
    )
    return runner.run(spec, check, build)


# --------------------------------------------------------------------------- Market report


def _brief_documents(inputs: BriefInputs) -> list[InputDocument]:
    return [
        contract_document(m)
        for m in (*inputs.snapshots, *inputs.regimes, *inputs.news, *inputs.quality_reports)
    ]


def _quality_issues(inputs: BriefInputs) -> bool:
    return (
        not inputs.snapshots
        or any(s.data_quality_status != "ok" for s in inputs.snapshots)
        or any(q.status != "pass" for q in inputs.quality_reports)
    )


def render_report_markdown(out: dict[str, Any], day: date, output_id: str) -> str:
    lines = [f"# {out['title']}", "", f"Date: {day.isoformat()} (UTC)  ", f"AI output: {output_id}"]
    lines += [
        "",
        "> AI-drafted report (status: draft). Numbers were checked against input",
        "> payloads; this is not investment advice and confers no trading decision.",
        "",
    ]
    for s in out["sections"]:
        lines += [f"## {s['heading']}", "", s["body"], ""]
        if s["citations"]:
            lines += ["Sources: " + ", ".join(s["citations"]), ""]
    if out["figures"]:
        lines += ["## Figures", "", "| Figure | Value | Unit | Source |", "|---|---|---|---|"]
        lines += [
            f"| {f['label']} | {f['value']} | {f['unit']} | {f['source_id']}{f['json_pointer']} |"
            for f in out["figures"]
        ]
        lines.append("")
    lines += ["## Data gaps and quality", ""]
    lines += [f"- {gap}" for gap in out["data_gaps"]] or ["- none reported"]
    return "\n".join(lines) + "\n"


def market_report(runner: AIRunner, inputs: BriefInputs) -> WorkflowResult:
    """Market Analyst + Report Writer: daily briefing. Every number must trace to an input."""
    docs = _brief_documents(inputs)
    unverified = {
        e.event_id: e.verification_status
        for e in inputs.news
        if e.verification_status not in {"verified_primary", "corroborated"}
    }

    def check(out: dict[str, Any], report: GuardrailReport) -> None:
        allowed = g.allowed_sources(docs)
        report.extend(g.check_citations(_cited(out["sections"], "/sections"), allowed))
        report.extend(g.check_figures(out["figures"], docs))
        texts = _texts(out, "", ["title"])
        for i, s in enumerate(out["sections"]):
            sec_texts = _texts(s, f"/sections/{i}", ["heading", "body"])
            texts += sec_texts
            for cited in s["citations"]:
                if cited in unverified:
                    for path, text in sec_texts:
                        report.extend(g.check_unverified_as_fact(text, unverified[cited], path))
        for i, f in enumerate(out["figures"]):
            texts += _texts(f, f"/figures/{i}", ["label"])
        texts += [(f"/data_gaps/{i}", gap) for i, gap in enumerate(out["data_gaps"])]
        _common_text_checks(texts, report, docs, numeric=True, extra_dates={inputs.day.isoformat()})
        if _quality_issues(inputs) and not out["data_gaps"]:
            report.extend(
                [
                    Violation(
                        "missing_data_quality_disclosure",
                        "inputs are missing or degraded but data_gaps is empty",
                        "/data_gaps",
                    )
                ]
            )

    def build(
        out: dict[str, Any], output_id: str, prov: dict[str, Any]
    ) -> tuple[list[BaseModel], dict[str, str]]:
        return [], {"report.md": render_report_markdown(out, inputs.day, output_id)}

    spec = _Spec(
        workflow="market_report",
        prompt_id="market_report",
        task_type="market_report",
        output_contract=None,
        output_schema=MARKET_REPORT_SCHEMA,
        task=(
            f"Write the daily BTC market briefing for {inputs.day.isoformat()} (UTC) from the "
            "input MarketSnapshots, MarketRegimes, NewsEvents and DataQualityReports. Explain "
            "measurements and unusual behavior; list every data gap or quality issue. Each "
            "headline number goes into 'figures' with the source document id and the JSON "
            "pointer of the value inside that document."
        ),
        documents=docs,
    )
    return runner.run(spec, check, build)


def dry_run_report_output(inputs: BriefInputs) -> dict[str, Any]:
    """Deterministic, template-based report output (used by the fake provider for dry runs).
    It only restates input values, so it passes the same guardrails as a model response."""
    sections: list[dict[str, Any]] = []
    figures: list[dict[str, Any]] = []
    for s in inputs.snapshots:
        sections.append(
            {
                "heading": f"{s.instrument.symbol} {s.instrument.market_type} {s.timeframe}",
                "body": (
                    f"Close {s.close_price} as of {to_iso_z(s.as_of)}; data quality "
                    f"{s.data_quality_status}."
                ),
                "citations": [s.snapshot_id],
            }
        )
        figures.append(
            {
                "figure_id": f"close_{s.snapshot_id}",
                "label": f"{s.instrument.symbol} close",
                "value": float(s.close_price),
                "unit": s.instrument.quote_asset,
                "source_id": s.snapshot_id,
                "json_pointer": "/close_price",
            }
        )
    for r in inputs.regimes:
        sections.append(
            {
                "heading": f"Regime {r.instrument.symbol} {r.timeframe}",
                "body": (
                    f"Regime label {r.regime_label}: trend {r.trend_state}, volatility "
                    f"{r.volatility_state}, momentum {r.momentum_state}."
                ),
                "citations": [r.regime_id],
            }
        )
    if inputs.news:
        sections.append(
            {
                "heading": "News",
                "body": "\n".join(
                    f"- {e.canonical_title} (status: {e.verification_status})" for e in inputs.news
                ),
                "citations": [e.event_id for e in inputs.news],
            }
        )
    gaps = (
        [f"No market snapshots available for {inputs.day.isoformat()}."]
        if not inputs.snapshots
        else []
    )
    gaps += [
        f"Snapshot {s.snapshot_id} data quality is {s.data_quality_status}."
        for s in inputs.snapshots
        if s.data_quality_status != "ok"
    ]
    gaps += [
        f"Data quality report {q.report_id} status {q.status}."
        for q in inputs.quality_reports
        if q.status != "pass"
    ]
    if not sections:
        sections.append(
            {"heading": "No data", "body": "No input data was available.", "citations": []}
        )
    return {
        "title": f"Daily market briefing {inputs.day.isoformat()}",
        "sections": sections,
        "figures": figures,
        "data_gaps": gaps,
    }


# --------------------------------------------------------------------------- Risk Analyst


def risk_analyst(
    runner: AIRunner,
    subject: RiskAssessment | ValidationReport,
    *,
    supporting: Sequence[BaseModel] = (),
) -> WorkflowResult:
    """Explain a deterministic RiskAssessment/ValidationReport. Cannot change it: the output has
    no decision field, escalation/override language is rejected and no contract is produced."""
    subject_id = subject.assessment_id if isinstance(subject, RiskAssessment) else subject.report_id
    docs = [contract_document(subject)] + [contract_document(m) for m in supporting]

    def check(out: dict[str, Any], report: GuardrailReport) -> None:
        allowed = g.allowed_sources(docs)
        if out["subject_id"] != subject_id:
            report.extend([Violation("target_mismatch", "explanation targets another record")])
        report.extend(g.check_citations(_cited(out["concerns"], "/concerns"), allowed))
        texts = _texts(out, "", ["explanation"])
        for i, c in enumerate(out["concerns"]):
            texts += _texts(c, f"/concerns/{i}", ["description"])
        texts += [
            (f"/questions_for_reviewer/{i}", q) for i, q in enumerate(out["questions_for_reviewer"])
        ]
        _common_text_checks(texts, report, docs, numeric=True)

    def build(
        out: dict[str, Any], output_id: str, prov: dict[str, Any]
    ) -> tuple[list[BaseModel], dict[str, str]]:
        return [], {}

    spec = _Spec(
        workflow="risk_analyst",
        prompt_id="risk_analyst",
        task_type="risk_explanation",
        output_contract=None,
        output_schema=RISK_ANALYST_SCHEMA,
        task=(
            f"Explain {type(subject).__name__} '{subject_id}' in plain language for a human "
            "reviewer: what was checked, which checks failed or passed and why, and what "
            "concerns or open questions remain. The deterministic decision is final; do not "
            "argue for changing it."
        ),
        documents=docs,
    )
    return runner.run(spec, check, build)

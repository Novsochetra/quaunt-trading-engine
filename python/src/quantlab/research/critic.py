"""Deterministic Research Critic (``critic='deterministic'``).

Pure rules over stored records; each rule yields ``ResearchCritique`` issues. Severity scale:
``blocking`` (a finding may not be accepted), ``major`` (needs revision), ``minor``, ``info``.

Rules (``research.critic@1``):

==========================  ==============================================================
rule                        trigger
==========================  ==============================================================
lookahead.feature_unknown   feature ref not resolvable -> look-ahead safety unverifiable
lookahead.label_as_feature  feature/condition identifier looks like a label (``fwd_``...)
lookahead.condition_ref     condition/baseline uses identifiers that are not feature refs
lookahead.label_kind        label definition is not a known forward label
overlap.uncorrected         horizon > 1 bar with ``overlap_handling='none'``
multiple_testing.none       > 1 test in a run (or > 1 experiment per hypothesis) and no
                            correction
sample_size.small           n_treatment below the minimum (blocking below 10)
regime.single_period        significance disappears when one split group is left out, or
                            the effect sign is inconsistent across split groups
significance.no_test        significance claimed without a p-value / defined test
causality.language          causal wording in a finding whose evidence is correlational
causality.evidence_type     ``quasi_experimental`` without an event-study experiment
data_quality.failed         Engine 01 data-quality report ``fail`` (``warn`` -> minor) for
                            an input dataset version
result.failed               the run failed (cannot support a finding)
baseline.missing            empty baseline
hypothesis.review           AI-drafted hypothesis not reviewed by a human
hypothesis.direction        statistical alternative inconsistent with expected direction
==========================  ==============================================================
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from quantlab.common.hashing import deterministic_id
from quantlab.common.provenance import provenance
from quantlab.contracts import from_payload
from quantlab.contracts.generated.experiment_definition_schema import ExperimentDefinition
from quantlab.contracts.generated.experiment_result_schema import ExperimentResult
from quantlab.contracts.generated.hypothesis_schema import Hypothesis
from quantlab.contracts.generated.research_critique_schema import ResearchCritique
from quantlab.contracts.generated.research_finding_schema import ResearchFinding
from quantlab.research import conditions
from quantlab.research.analysis import MetricRow
from quantlab.research.features import UnknownFeatureError, resolve_feature
from quantlab.research.frames import LABEL_KINDS, parse_label
from quantlab.research.stats import MIN_SAMPLE_BLOCK, MIN_SAMPLE_WARN

CRITIC_VERSION = "research.critic@1"
PRODUCER = "engine03.research.critic"
PRODUCER_VERSION = "1.0.0"

_LABEL_LIKE = re.compile(r"^(fwd|future|label|lead|target|next)_|_(fwd|future|lead)(_|$)")
CAUSAL_PATTERNS = (
    r"\bcaus(e|es|ed|ing)\b",
    r"\bdrives?\b",
    r"\bdriven by\b",
    r"\bleads? to\b",
    r"\bresults? in\b",
    r"\bdue to\b",
    r"\bbecause\b",
    r"\bproduces?\b",
    r"\btriggers?\b",
    r"\bimpact of\b",
    r"\beffect of\b",
)
_CAUSAL_RE = re.compile("|".join(CAUSAL_PATTERNS), re.IGNORECASE)
_PROOF_RE = re.compile(r"\b(prov(e|en|es)|proof|certain(ly)?|guarantee[sd]?)\b", re.IGNORECASE)
_SIGNIF_RE = re.compile(r"\b(significant(ly)?|significance)\b", re.IGNORECASE)
_NEGATED_SIGNIF_RE = re.compile(r"\b(not|no|non|in)[- ]?(statistically )?significan", re.IGNORECASE)


@dataclass(frozen=True)
class Issue:
    rule: str
    category: str
    severity: str
    description: str
    suggested_check: str | None = None

    def payload(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "severity": self.severity,
            "description": f"[{self.rule}] {self.description}",
            "suggested_check": self.suggested_check,
        }


@dataclass
class CriticContext:
    """Everything a deterministic rule may look at (gathered from stored records)."""

    hypothesis: Hypothesis | None = None
    definition: ExperimentDefinition | None = None
    result: ExperimentResult | None = None
    metrics: list[MetricRow] = field(default_factory=list)
    finding: ResearchFinding | None = None
    family_size: int = 1  # experiments registered for the hypothesis
    family_methods: list[str] = field(default_factory=list)
    data_quality: dict[str, list[str]] = field(default_factory=dict)  # dataset@v -> statuses


# ----------------------------------------------------------------------------- definition
def _definition_rules(d: ExperimentDefinition, family_size: int) -> list[Issue]:
    out: list[Issue] = []
    feature_names: set[str] = set()
    for ref in (r.root for r in d.feature_refs):
        name = ref.split("@", 1)[0]
        if _LABEL_LIKE.search(name):
            out.append(
                Issue(
                    "lookahead.label_as_feature",
                    "lookahead",
                    "blocking",
                    f"feature {ref} looks like a forward label; labels must never feed features",
                    "Use only features computed from bars <= t.",
                )
            )
        try:
            rf = resolve_feature(ref)
        except UnknownFeatureError:
            out.append(
                Issue(
                    "lookahead.feature_unknown",
                    "lookahead",
                    "blocking",
                    f"feature {ref} is not a registered definition; its availability time and "
                    "lookback cannot be verified",
                    "Register the feature (name@version) with its formula and lookback.",
                )
            )
            continue
        feature_names.add(rf.name)
        if rf.spec.lookback_bars is None:
            out.append(
                Issue(
                    "lookahead.feature_unknown",
                    "lookahead",
                    "major",
                    f"feature {ref} has no declared lookback",
                    None,
                )
            )
    cond = d.condition.strip()
    texts = []
    if not cond.startswith(("event_times:", "event_requests:")) and cond not in ("", "true"):
        texts.append(("condition", cond))
    if d.baseline.strip().startswith("where:"):
        texts.append(("baseline", d.baseline.strip()[len("where:") :]))
    for what, text in texts:
        try:
            ids = conditions.identifiers(text)
        except conditions.ConditionError as exc:
            out.append(
                Issue("lookahead.condition_ref", "other", "blocking", f"{what}: {exc}", None)
            )
            continue
        for ident in ids:
            if _LABEL_LIKE.search(ident):
                out.append(
                    Issue(
                        "lookahead.label_as_feature",
                        "lookahead",
                        "blocking",
                        f"{what} references {ident!r}, which looks like a forward label",
                        "Conditions may only use features known at the bar close.",
                    )
                )
            elif ident not in feature_names:
                out.append(
                    Issue(
                        "lookahead.condition_ref",
                        "lookahead",
                        "blocking",
                        f"{what} references {ident!r}, which is not among the declared "
                        "feature refs (availability unverified)",
                        "Declare every identifier as a feature_ref.",
                    )
                )
    try:
        label = parse_label(d.label_definition)
        known = (*LABEL_KINDS, "car_log_return")
        if label.kind not in known:
            out.append(
                Issue(
                    "lookahead.label_kind",
                    "lookahead",
                    "blocking",
                    f"label kind {label.kind!r} is not a known forward label {known}",
                    None,
                )
            )
    except ValueError as exc:
        out.append(Issue("lookahead.label_kind", "other", "blocking", str(exc), None))
    horizons = [h.root for h in d.horizons_bars]
    if d.method != "event_study" and d.overlap_handling == "none" and max(horizons) > 1:
        out.append(
            Issue(
                "overlap.uncorrected",
                "overlapping_samples",
                "blocking",
                f"horizons {horizons} produce overlapping labels but overlap_handling='none'",
                "Use non_overlapping sampling, Newey-West (hac_t) or a block bootstrap.",
            )
        )
    corr = d.statistical_test.multiple_testing_correction
    if corr == "none" and len(horizons) > 1:
        out.append(
            Issue(
                "multiple_testing.none",
                "multiple_testing",
                "major",
                f"{len(horizons)} horizons are tested without a multiple-testing correction",
                "Use holm/bonferroni/benjamini_hochberg.",
            )
        )
    if family_size > 1:
        out.append(
            Issue(
                "multiple_testing.family",
                "multiple_testing",
                "info",
                f"hypothesis has {family_size} experiments (variants); all their primary tests "
                "form one family and are corrected together at decision time",
                None,
            )
        )
    if not d.baseline.strip():
        out.append(
            Issue("baseline.missing", "other", "blocking", "experiment has no baseline", None)
        )
    if d.statistical_test.name in ("bootstrap", "block_bootstrap") and d.random_seed is None:
        out.append(
            Issue("seed.missing", "other", "major", "bootstrap test without random_seed", None)
        )
    return out


def _hypothesis_rules(h: Hypothesis, d: ExperimentDefinition | None) -> list[Issue]:
    out: list[Issue] = []
    if h.origin == "ai" and h.review_status == "draft":
        out.append(
            Issue(
                "hypothesis.review",
                "other",
                "major",
                "AI-drafted hypothesis has not been reviewed by a human",
                "Human review (quantlab research hypothesis-review).",
            )
        )
    if h.null_hypothesis.strip().lower() == h.alternative_hypothesis.strip().lower():
        out.append(Issue("hypothesis.falsifiable", "other", "blocking", "H0 equals H1", None))
    if all(v.feature_ref is None for v in h.variables):
        out.append(
            Issue(
                "hypothesis.measurable",
                "other",
                "major",
                "no hypothesis variable is linked to a measurable feature_ref",
                None,
            )
        )
    if d is not None:
        alt = d.statistical_test.alternative
        exp = h.expected_direction
        consistent = (
            (exp == "positive" and alt in ("greater", "two-sided"))
            or (exp == "negative" and alt in ("less", "two-sided"))
            or (exp == "two_sided" and alt == "two-sided")
        )
        if not consistent:
            out.append(
                Issue(
                    "hypothesis.direction",
                    "other",
                    "major",
                    f"test alternative {alt!r} is inconsistent with expected direction {exp!r}",
                    None,
                )
            )
    return out


# --------------------------------------------------------------------------------- result
def _result_rules(ctx: CriticContext) -> list[Issue]:
    r = ctx.result
    assert r is not None
    d = ctx.definition
    out: list[Issue] = []
    if r.status == "failed":
        out.append(
            Issue(
                "result.failed",
                "other",
                "blocking",
                f"run failed: {r.error}",
                "Fix the definition/data and register a new experiment or re-run.",
            )
        )
        return out
    min_n = d.analysis.min_sample_size if d is not None and d.analysis else MIN_SAMPLE_WARN
    for t in r.tests:
        if t.significant_after_correction and t.p_value is None:
            out.append(
                Issue(
                    "significance.no_test",
                    "other",
                    "blocking",
                    f"{t.name} h={t.horizon_bars} is marked significant without a p-value",
                    None,
                )
            )
        n = t.n_treatment
        if n >= min_n:
            continue
        out.append(
            Issue(
                "sample_size.small",
                "sample_size",
                "blocking" if n < MIN_SAMPLE_BLOCK else "major",
                f"{t.name} h={t.horizon_bars}: n_treatment={n} (minimum {min_n})",
                "Extend the period or loosen the condition (as a new pre-registered variant).",
            )
        )
    if (
        len(r.tests) > 1
        and all(t.p_value_adjusted == t.p_value for t in r.tests if t.p_value is not None)
        and d is not None
        and d.statistical_test.multiple_testing_correction == "none"
    ):
        out.append(
            Issue(
                "multiple_testing.none",
                "multiple_testing",
                "major",
                f"{len(r.tests)} tests reported without multiple-testing correction",
                None,
            )
        )
    for w in r.warnings:
        if "without overlap correction" in w:
            out.append(Issue("overlap.uncorrected", "overlapping_samples", "blocking", w, None))
    # period / regime dependence
    sig = {
        t.horizon_bars: t
        for t in r.tests
        if t.significant_after_correction and t.p_value is not None
    }
    alpha = d.statistical_test.alpha if d is not None else 0.05
    min_consistency = (
        d.analysis.decision_rule.min_sign_consistency if d is not None and d.analysis else 0.5
    )
    for m in ctx.metrics:
        if m.horizon_bars not in sig or m.value is None:
            continue
        if m.metric == "stability.loo_max_p" and m.value > alpha:
            out.append(
                Issue(
                    "regime.single_period",
                    "regime_dependence",
                    "major",
                    f"h={m.horizon_bars}: significance depends on a single {m.group} group "
                    f"(leave-one-out max p={m.value:.3g})",
                    "Report per-group results; test in further periods/regimes.",
                )
            )
        if m.metric == "stability.sign_consistency" and m.value < min_consistency:
            out.append(
                Issue(
                    "regime.single_period",
                    "regime_dependence",
                    "major",
                    f"h={m.horizon_bars}: effect sign consistent in only {m.value:.0%} of "
                    f"{m.group} groups",
                    None,
                )
            )
    return out


def _data_quality_rules(ctx: CriticContext) -> list[Issue]:
    out: list[Issue] = []
    if ctx.definition is None:
        return out
    for ref in ctx.definition.datasets:
        key = f"{ref.dataset_id}@{ref.dataset_version}"
        statuses = ctx.data_quality.get(key, [])
        if "fail" in statuses:
            out.append(
                Issue(
                    "data_quality.failed",
                    "data_quality",
                    "major",
                    f"input dataset {key} has a failed data-quality report",
                    "Inspect the DataQualityReport checks and gaps in the tested range.",
                )
            )
        elif "warn" in statuses:
            out.append(
                Issue(
                    "data_quality.failed",
                    "data_quality",
                    "minor",
                    f"input dataset {key} has data-quality warnings",
                    None,
                )
            )
        elif not statuses:
            out.append(
                Issue(
                    "data_quality.unknown",
                    "data_quality",
                    "info",
                    f"no data-quality report registered for {key}",
                    None,
                )
            )
    return out


# -------------------------------------------------------------------------------- finding
def causal_phrases(text: str) -> list[str]:
    return sorted({m.group(0).lower() for m in _CAUSAL_RE.finditer(text)})


def _finding_rules(f: ResearchFinding, ctx: CriticContext) -> list[Issue]:
    out: list[Issue] = []
    text = " ".join([f.summary, *f.limitations])
    phrases = causal_phrases(f.summary)
    if phrases and f.evidence_type == "correlational":
        out.append(
            Issue(
                "causality.language",
                "causality_claim",
                "blocking",
                f"causal wording {phrases} in a finding with correlational evidence",
                "Rephrase as association ('is associated with', 'precedes').",
            )
        )
    if f.evidence_type == "quasi_experimental" and "event_study" not in ctx.family_methods:
        out.append(
            Issue(
                "causality.evidence_type",
                "causality_claim",
                "blocking",
                "quasi_experimental evidence requires an event-study design",
                None,
            )
        )
    if _PROOF_RE.search(f.summary):
        out.append(
            Issue(
                "significance.no_test",
                "other",
                "blocking",
                "findings may not claim proof or certainty",
                None,
            )
        )
    claims_sig = bool(_SIGNIF_RE.search(text)) and not _NEGATED_SIGNIF_RE.search(text)
    has_sig = ctx.result is not None and any(
        t.significant_after_correction for t in ctx.result.tests
    )
    if claims_sig and not has_sig and f.conclusion == "accepted":
        out.append(
            Issue(
                "significance.no_test",
                "other",
                "blocking",
                "significance claimed but no cited test is significant after correction",
                None,
            )
        )
    return out


# ----------------------------------------------------------------------------------- API
def evaluate(target_type: str, ctx: CriticContext) -> list[Issue]:
    """All issues for a target (``hypothesis``, ``experiment``, ``result``, ``finding``)."""
    issues: list[Issue] = []
    if target_type == "hypothesis":
        assert ctx.hypothesis is not None
        issues += _hypothesis_rules(ctx.hypothesis, ctx.definition)
    elif target_type == "experiment":
        assert ctx.definition is not None
        issues += _definition_rules(ctx.definition, ctx.family_size)
        if ctx.hypothesis is not None:
            issues += _hypothesis_rules(ctx.hypothesis, ctx.definition)
        issues += _data_quality_rules(ctx)
    elif target_type == "result":
        if ctx.definition is not None:
            issues += _definition_rules(ctx.definition, ctx.family_size)
            if ctx.hypothesis is not None:
                issues += _hypothesis_rules(ctx.hypothesis, ctx.definition)
        issues += _result_rules(ctx)
        issues += _data_quality_rules(ctx)
    elif target_type == "finding":
        assert ctx.finding is not None
        issues += _finding_rules(ctx.finding, ctx)
    else:
        raise ValueError(f"unsupported critique target {target_type!r}")
    # de-duplicate identical issues while keeping order
    seen: set[tuple[str, str, str]] = set()
    unique: list[Issue] = []
    for i in issues:
        key = (i.rule, i.severity, i.description)
        if key not in seen:
            seen.add(key)
            unique.append(i)
    return unique


def overall_of(issues: Sequence[Issue]) -> str:
    if any(i.severity == "blocking" for i in issues):
        return "blocking"
    if any(i.severity == "major" for i in issues):
        return "needs_revision"
    return "no_blocking_issues"


def build_critique(
    target_type: str, target_id: str, issues: list[Issue], created_at: datetime
) -> ResearchCritique:
    """Deterministic critique contract; the id is derived from target + issues, so
    re-critiquing unchanged records is idempotent."""
    payloads = [i.payload() for i in issues]
    critique_id = deterministic_id("crt", CRITIC_VERSION, target_type, target_id, payloads)
    return from_payload(
        ResearchCritique,
        {
            "schema_version": "1.0.0",
            "critique_id": critique_id,
            "target_type": target_type,
            "target_id": target_id,
            "issues": payloads,
            "overall": overall_of(issues),
            "critic": "deterministic",
            "ai_output_id": None,
            "review_status": "draft",
            "provenance": provenance(
                PRODUCER,
                PRODUCER_VERSION,
                sources=[{"kind": "contract", "ref": f"{target_type}:{target_id}"}],
                created_at=created_at,
                notes=CRITIC_VERSION,
            ),
        },
    )

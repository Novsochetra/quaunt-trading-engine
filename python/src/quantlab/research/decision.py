"""Pre-registered deterministic decision rule ``research.decision_rule@1`` (pure).

Input: the hypothesis' expected direction and, for every experiment of the hypothesis, its
definition, the cited result and the result's stored metrics. All primary tests of all
experiments (variants included) form **one family** and are corrected together with the
definitions' correction method (``holm`` if none was declared - conservative) at the smallest
declared ``alpha``.

* **accepted** - no blocking critique, every primary test significant after family correction
  in the expected direction (one common sign for two-sided hypotheses), ``|effect| >=
  min_effect_size``, split sign consistency ``>= min_sign_consistency`` and no single split group
  driving significance (leave-one-out ``p <= alpha``).
* **rejected** - no blocking critique and either a primary effect CI lies entirely on the wrong
  side of zero, or no primary test is significant in the expected direction and every primary
  effect CI excludes effects of practical size (``min_effect_size``).
* **inconclusive** - everything else (including failed runs and blocking critiques).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from quantlab.contracts.generated.experiment_definition_schema import ExperimentDefinition
from quantlab.contracts.generated.experiment_result_schema import ExperimentResult
from quantlab.research.analysis import MetricRow
from quantlab.research.stats import Correction, adjust_pvalues

RULE_ID = "research.decision_rule@1"


@dataclass(frozen=True)
class FamilyTest:
    experiment_id: str
    result_id: str
    name: str
    horizon_bars: int
    p_value: float | None
    family_p_adjusted: float | None
    effect_size: float | None
    effect_ci_low: float | None
    effect_ci_high: float | None
    sign_consistency: float | None
    loo_max_p: float | None
    primary: bool

    def sign(self) -> float:
        if self.effect_size is not None and self.effect_size != 0:
            return math.copysign(1.0, self.effect_size)
        if self.effect_ci_low is not None and self.effect_ci_high is not None:
            mid = (self.effect_ci_low + self.effect_ci_high) / 2
            return 0.0 if mid == 0 else math.copysign(1.0, mid)
        return 0.0


@dataclass
class RuleOutcome:
    conclusion: str
    reasons: list[str] = field(default_factory=list)
    family: list[FamilyTest] = field(default_factory=list)
    correction: str = "holm"
    alpha: float = 0.05


def _metric(metrics: list[MetricRow], name: str, h: int, *, agg: str = "min") -> float | None:
    vals = [
        m.value for m in metrics if m.metric == name and m.horizon_bars == h and m.value is not None
    ]
    if not vals:
        return None
    return min(vals) if agg == "min" else max(vals)


def evaluate_rule(
    expected_direction: str,
    items: list[tuple[ExperimentDefinition, ExperimentResult, list[MetricRow]]],
    *,
    blocking_critique: bool,
) -> RuleOutcome:
    completed = [(d, r, m) for d, r, m in items if r.status == "completed"]
    out = RuleOutcome("inconclusive")
    if not completed:
        out.reasons.append("no completed experiment result")
        return out
    corrections = [d.statistical_test.multiple_testing_correction for d, _, _ in completed]
    declared = [c for c in corrections if c != "none"]
    correction: Correction = declared[0] if declared else "holm"
    alpha = min(d.statistical_test.alpha for d, _, _ in completed)
    out.correction, out.alpha = correction, alpha
    raw: list[tuple[ExperimentDefinition, ExperimentResult, list[MetricRow], Any]] = [
        (d, r, m, t) for d, r, m in completed for t in r.tests
    ]
    adjusted = adjust_pvalues([t.p_value for *_, t in raw], correction)
    min_effect = 0.0
    min_consistency = 0.0
    for (d, r, m, t), adj in zip(raw, adjusted, strict=True):
        rule = d.analysis.decision_rule if d.analysis else None
        primary_h = (
            {h.root for h in rule.primary_horizons} if rule else {h.root for h in d.horizons_bars}
        )
        if rule:
            min_effect = max(min_effect, rule.min_effect_size)
            min_consistency = max(min_consistency, rule.min_sign_consistency)
        h = t.horizon_bars
        out.family.append(
            FamilyTest(
                d.experiment_id,
                r.result_id,
                t.name,
                h,
                t.p_value,
                adj,
                t.effect_size,
                _metric(m, "effect_ci_low", h),
                _metric(m, "effect_ci_high", h),
                _metric(m, "stability.sign_consistency", h),
                _metric(m, "stability.loo_max_p", h, agg="max"),
                h in primary_h,
            )
        )
    primary = [f for f in out.family if f.primary]
    if not primary:
        out.reasons.append("no primary test in the cited results")
        return out
    want = {"positive": 1.0, "negative": -1.0}.get(expected_direction, 0.0)

    def dir_ok(f: FamilyTest) -> bool:
        return f.sign() == want if want else f.sign() != 0

    def significant(f: FamilyTest) -> bool:
        return f.family_p_adjusted is not None and f.family_p_adjusted <= alpha

    if blocking_critique:
        out.reasons.append("a critique has blocking issues")
        return out
    accept_reasons: list[str] = []
    for f in primary:
        tag = f"{f.experiment_id} {f.name} h={f.horizon_bars}"
        if not significant(f):
            accept_reasons.append(f"{tag}: not significant after family {correction} correction")
        elif not dir_ok(f):
            accept_reasons.append(f"{tag}: effect in the unexpected direction")
        if f.effect_size is None or abs(f.effect_size) < min_effect:
            accept_reasons.append(f"{tag}: |effect| below minimum {min_effect}")
        if f.sign_consistency is not None and f.sign_consistency < min_consistency:
            accept_reasons.append(
                f"{tag}: sign consistency {f.sign_consistency:.2f} < {min_consistency}"
            )
        if f.loo_max_p is not None and f.loo_max_p > alpha:
            accept_reasons.append(f"{tag}: significance depends on one split group")
    if not want and len({f.sign() for f in primary}) > 1:
        accept_reasons.append("primary effects have mixed signs")
    if not accept_reasons:
        out.conclusion = "accepted"
        out.reasons.append("all primary tests significant in the expected direction and stable")
        return out
    # rejection
    wrong = []
    for f in primary:
        lo, hi = f.effect_ci_low, f.effect_ci_high
        if lo is None or hi is None:
            continue
        if (want > 0 and hi < 0) or (want < 0 and lo > 0):
            wrong.append(f)
    if wrong:
        out.conclusion = "rejected"
        out.reasons.append(
            "effect CI entirely in the opposite direction: "
            + ", ".join(f"{f.experiment_id} h={f.horizon_bars}" for f in wrong)
        )
        return out
    none_sig = not any(significant(f) and dir_ok(f) for f in primary)

    def excludes_practical(f: FamilyTest) -> bool:
        lo, hi = f.effect_ci_low, f.effect_ci_high
        if lo is None or hi is None:
            return False
        if want > 0:
            return hi < min_effect
        if want < 0:
            return lo > -min_effect
        return lo > -min_effect and hi < min_effect

    if none_sig and min_effect > 0 and all(excludes_practical(f) for f in primary):
        out.conclusion = "rejected"
        out.reasons.append(
            f"no primary test significant and every effect CI excludes |effect| >= {min_effect}"
        )
        return out
    out.reasons += accept_reasons
    return out

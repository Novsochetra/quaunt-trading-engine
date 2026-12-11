"""Lifecycle state machine, deterministic critic rules and the decision rule (pure)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from quantlab.research import critic, lifecycle
from quantlab.research.analysis import MetricRow
from quantlab.research.decision import evaluate_rule
from tests.research.helpers import definition, finding, hypothesis, result, stat_test


# ------------------------------------------------------------------------------- lifecycle
@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("proposed", "experiment_defined"),
        ("experiment_defined", "evaluated"),
        ("evaluated", "critiqued"),
        ("evaluated", "experiment_defined"),
        ("critiqued", "accepted"),
        ("critiqued", "rejected"),
        ("critiqued", "inconclusive"),
        ("inconclusive", "experiment_defined"),
    ],
)
def test_legal_transitions(current: str, target: str) -> None:
    lifecycle.check_hypothesis_transition(current, target)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("proposed", "accepted"),  # no skipping experiment/evaluation/critique
        ("proposed", "evaluated"),
        ("experiment_defined", "critiqued"),
        ("evaluated", "accepted"),  # critique is mandatory before a decision
        ("accepted", "experiment_defined"),  # terminal
        ("rejected", "accepted"),
        ("inconclusive", "accepted"),
        ("bogus", "proposed"),
    ],
)
def test_illegal_transitions(current: str, target: str) -> None:
    with pytest.raises(lifecycle.IllegalTransitionError):
        lifecycle.check_hypothesis_transition(current, target)


def test_question_transitions_and_helpers() -> None:
    lifecycle.check_question_transition("open", "in_progress")
    lifecycle.check_question_transition("answered", "in_progress")
    with pytest.raises(lifecycle.IllegalTransitionError):
        lifecycle.check_question_transition("open", "answered")
    assert lifecycle.stage_after_experiment_registered("proposed") == "experiment_defined"
    assert lifecycle.stage_after_experiment_registered("experiment_defined") is None
    assert lifecycle.stage_after_experiment_registered("critiqued") == "experiment_defined"
    with pytest.raises(lifecycle.IllegalTransitionError):
        lifecycle.stage_after_experiment_registered("accepted")
    assert lifecycle.stage_after_run("experiment_defined", completed=True) == "evaluated"
    assert lifecycle.stage_after_run("experiment_defined", completed=False) is None


# ---------------------------------------------------------------------------------- critic
def _rules(target: str, ctx: critic.CriticContext) -> dict[str, str]:
    return {i.rule: i.severity for i in critic.evaluate(target, ctx)}


def test_clean_experiment_has_no_blocking_issues() -> None:
    ctx = critic.CriticContext(hypothesis=hypothesis(), definition=definition())
    issues = critic.evaluate("experiment", ctx)
    assert critic.overall_of(issues) == "no_blocking_issues"


def test_lookahead_rules() -> None:
    d = definition(feature_refs=["fwd_return_1@1", "nope@1"], condition="fwd_return_1 > 0")
    r = _rules("experiment", critic.CriticContext(definition=d))
    assert r["lookahead.label_as_feature"] == "blocking"
    assert r["lookahead.feature_unknown"] == "blocking"
    d = definition(condition="roc_24 > 0 and dist_sma_50 > 0")
    assert (
        _rules("experiment", critic.CriticContext(definition=d))["lookahead.condition_ref"]
        == "blocking"
    )
    d = definition(label_definition="past_return")
    assert (
        _rules("experiment", critic.CriticContext(definition=d))["lookahead.label_kind"]
        == "blocking"
    )


def test_overlap_and_multiple_testing_rules() -> None:
    d = definition(
        overlap_handling="none",
        statistical_test={
            "name": "welch_t",
            "alpha": 0.05,
            "alternative": "two-sided",
            "multiple_testing_correction": "none",
        },
    )
    r = _rules("experiment", critic.CriticContext(definition=d, family_size=3))
    assert r["overlap.uncorrected"] == "blocking"
    assert r["multiple_testing.none"] == "major"
    assert r["multiple_testing.family"] == "info"


def test_result_rules_sample_size_failure_and_single_period() -> None:
    d = definition()
    small = result([stat_test(1, n_treatment=8), stat_test(4, n_treatment=20)])
    r = critic.evaluate("result", critic.CriticContext(definition=d, result=small))
    sev = [i.severity for i in r if i.rule == "sample_size.small"]
    assert sorted(sev) == ["blocking", "major"]
    failed = result([], status="failed", error="ValueError: boom")
    assert (
        _rules("result", critic.CriticContext(definition=d, result=failed))["result.failed"]
        == "blocking"
    )
    metrics = [
        MetricRow("stability.loo_max_p", 1, "year", 0.3),
        MetricRow("stability.sign_consistency", 4, "year", 0.25),
    ]
    res = result([stat_test(1), stat_test(4)])
    r2 = critic.evaluate("result", critic.CriticContext(definition=d, result=res, metrics=metrics))
    assert sum(i.rule == "regime.single_period" for i in r2) == 2
    no_p = result([stat_test(1, p_value=None, significant_after_correction=True)])
    assert (
        _rules("result", critic.CriticContext(definition=d, result=no_p))["significance.no_test"]
        == "blocking"
    )


def test_data_quality_and_hypothesis_rules() -> None:
    d = definition()
    key = "candles.binance.spot.BTCUSDT.1h@1"
    r = _rules("experiment", critic.CriticContext(definition=d, data_quality={key: ["fail"]}))
    assert r["data_quality.failed"] == "major"
    r = _rules("experiment", critic.CriticContext(definition=d, data_quality={key: ["warn"]}))
    assert r["data_quality.failed"] == "minor"
    h = hypothesis(
        origin="ai", ai_output_id="ai_1", review_status="draft", expected_direction="negative"
    )
    d2 = definition(
        statistical_test={
            "name": "hac_t",
            "alpha": 0.05,
            "alternative": "greater",
            "multiple_testing_correction": "holm",
        }
    )
    r = _rules("hypothesis", critic.CriticContext(hypothesis=h, definition=d2))
    assert r["hypothesis.review"] == "major"
    assert r["hypothesis.direction"] == "major"


def test_finding_rules_causal_language_proof_and_evidence_type() -> None:
    res = result([stat_test(1)])
    f = finding(summary="Rising open interest causes stronger returns because of new money.")
    r = critic.evaluate("finding", critic.CriticContext(finding=f, result=res))
    assert any(i.rule == "causality.language" and i.severity == "blocking" for i in r)
    f = finding(summary="This proves momentum works.")
    assert (
        _rules("finding", critic.CriticContext(finding=f, result=res))["significance.no_test"]
        == "blocking"
    )
    f = finding(evidence_type="quasi_experimental")
    ctx = critic.CriticContext(
        finding=f, result=res, family_methods=["conditional_forward_returns"]
    )
    assert _rules("finding", ctx)["causality.evidence_type"] == "blocking"
    ctx.family_methods = ["event_study"]
    assert "causality.evidence_type" not in _rules("finding", ctx)
    nosig = result([stat_test(1, significant_after_correction=False, p_value_adjusted=0.4)])
    f = finding(summary="Momentum is significantly associated with returns.")
    assert (
        _rules("finding", critic.CriticContext(finding=f, result=nosig))["significance.no_test"]
        == "blocking"
    )
    f = finding(
        summary="Momentum is not significantly associated with returns.", conclusion="rejected"
    )
    assert critic.evaluate("finding", critic.CriticContext(finding=f, result=nosig)) == []


def test_critique_is_deterministic_and_idempotent() -> None:
    issues = critic.evaluate(
        "experiment", critic.CriticContext(definition=definition(overlap_handling="none"))
    )
    a = critic.build_critique("experiment", "exp_test", issues, datetime(2026, 1, 1, tzinfo=UTC))
    b = critic.build_critique("experiment", "exp_test", issues, datetime(2026, 2, 1, tzinfo=UTC))
    assert a.critique_id == b.critique_id
    assert a.overall == "blocking" and a.critic == "deterministic"


# -------------------------------------------------------------------------------- decision
def _metrics(h: int, lo: float, hi: float, cons: float = 1.0) -> list[MetricRow]:
    return [
        MetricRow("effect_ci_low", h, "", lo),
        MetricRow("effect_ci_high", h, "", hi),
        MetricRow("stability.sign_consistency", h, "year", cons),
    ]


def test_rule_accepts_significant_stable_effect() -> None:
    d = definition()
    r = result([stat_test(1), stat_test(4)])
    m = _metrics(1, 0.1, 0.3) + _metrics(4, 0.1, 0.3)
    out = evaluate_rule("positive", [(d, r, m)], blocking_critique=False)
    assert out.conclusion == "accepted"
    assert evaluate_rule("positive", [(d, r, m)], blocking_critique=True).conclusion == (
        "inconclusive"
    )


def test_rule_family_correction_across_variants() -> None:
    d1 = definition()
    d2 = definition(experiment_id="exp_test_v2")
    # each p=0.02 alone is significant; four tests in the family under Holm are not
    r1 = result([stat_test(1, p_value=0.02), stat_test(4, p_value=0.02)])
    r2 = result(
        [stat_test(1, p_value=0.02), stat_test(4, p_value=0.02)],
        result_id="res_2",
        experiment_id="exp_test_v2",
    )
    m = _metrics(1, 0.1, 0.3) + _metrics(4, 0.1, 0.3)
    alone = evaluate_rule("positive", [(d1, r1, m)], blocking_critique=False)
    assert alone.conclusion == "accepted"
    both = evaluate_rule("positive", [(d1, r1, m), (d2, r2, m)], blocking_critique=False)
    assert both.conclusion == "inconclusive"
    assert all(f.family_p_adjusted == pytest.approx(0.08) for f in both.family)


def test_rule_rejects_wrong_direction_and_negligible_effects() -> None:
    d = definition()
    r = result([stat_test(1, effect_size=-0.2, p_value=0.001), stat_test(4, effect_size=-0.1)])
    out = evaluate_rule(
        "positive",
        [(d, r, _metrics(1, -0.3, -0.1) + _metrics(4, -0.2, -0.01))],
        blocking_critique=False,
    )
    assert out.conclusion == "rejected"
    r = result(
        [stat_test(1, effect_size=0.005, p_value=0.6), stat_test(4, effect_size=0.0, p_value=0.9)]
    )
    out = evaluate_rule(
        "positive",
        [(d, r, _metrics(1, -0.02, 0.03) + _metrics(4, -0.03, 0.04))],
        blocking_critique=False,
    )
    assert out.conclusion == "rejected"  # CIs exclude g >= 0.05
    out = evaluate_rule(
        "positive",
        [(d, r, _metrics(1, -0.1, 0.2) + _metrics(4, -0.1, 0.2))],
        blocking_critique=False,
    )
    assert out.conclusion == "inconclusive"  # wide CIs: cannot exclude a practical effect


def test_rule_failed_results_inconclusive() -> None:
    out = evaluate_rule(
        "positive",
        [(definition(), result([], status="failed", error="x"), [])],
        blocking_critique=False,
    )
    assert out.conclusion == "inconclusive"
    assert out.reasons == ["no completed experiment result"]

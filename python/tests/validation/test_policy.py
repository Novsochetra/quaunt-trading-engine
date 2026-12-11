"""Gate policy: cumulative, versioned, multiple metrics, decision rules."""

from __future__ import annotations

import dataclasses

import pytest

from quantlab.validation.policy import (
    DEFAULT_POLICY,
    REPORT_STAGES,
    GateResult,
    GateSpec,
    compare,
    decide,
    evaluate_gates,
)


def test_every_stage_has_several_distinct_metrics_and_rationales() -> None:
    for stage in REPORT_STAGES:
        gates = DEFAULT_POLICY.for_stage(stage)
        assert len({g.metric for g in gates}) >= 3, stage
        assert all(g.rationale.strip() for g in gates)
    oos = {g.metric for g in DEFAULT_POLICY.for_stage("out_of_sample_validation")}
    # never one metric: OOS needs Sharpe AND CI AND return AND PF AND drawdown AND stress ...
    for m in (
        "oos.sharpe",
        "oos.sharpe_ci_low",
        "oos.profit_factor",
        "oos.max_drawdown",
        "stress.x2.net_return",
        "sensitivity.median_ratio",
        "regime.max_pnl_share",
        "oos.trade_count",
        "leakage.blocking_findings",
        "is.deflated_sharpe",
    ):
        assert m in oos


def test_gates_are_cumulative_by_stage() -> None:
    sizes = [len(DEFAULT_POLICY.for_stage(s)) for s in REPORT_STAGES]
    assert sizes == sorted(sizes) and len(set(sizes)) == len(sizes)
    with pytest.raises(ValueError):
        DEFAULT_POLICY.for_stage("human_approval")


def test_policy_content_hash_is_versioned() -> None:
    changed = dataclasses.replace(
        DEFAULT_POLICY,
        gates=tuple(
            dataclasses.replace(g, threshold=0.5) if g.gate == "oos_max_drawdown" else g
            for g in DEFAULT_POLICY.gates
        ),
    )
    assert changed.content_hash != DEFAULT_POLICY.content_hash
    assert DEFAULT_POLICY.ref()["version"] == 1


def test_compare_and_missing_values() -> None:
    assert compare(1.0, ">", 0) and not compare(0.0, ">", 0) and compare(0.0, ">=", 0)
    assert not compare(None, ">=", 0) and not compare(float("nan"), "<=", 1)


def _r(kind: str, passed: bool, value: float | None = 1.0) -> GateResult:
    return GateResult("g", passed, "m", value, 0.0, ">", None, kind)  # type: ignore[arg-type]


def test_decision_rules() -> None:
    assert decide([_r("quality", True), _r("evidence", True)]) == "pass"
    assert decide([_r("integrity", False)]) == "fail"
    assert decide([_r("quality", False, -1.0)]) == "fail"
    assert decide([_r("quality", False, None)]) == "needs_more_research"
    assert decide([_r("evidence", False, 3.0), _r("quality", True)]) == "needs_more_research"
    assert decide([_r("evidence", False), _r("quality", False, -2.0)]) == "fail"


def test_evaluate_gates_marks_unmeasurable() -> None:
    res = evaluate_gates(DEFAULT_POLICY, "exploratory_backtest", {"is.trade_count": 50})
    by = {g.gate: g for g in res}
    assert by["is_min_trades"].passed
    assert not by["costs_modelled"].passed
    assert "not measurable" in (by["costs_modelled"].details or "")


def test_custom_gate_spec_roundtrip() -> None:
    g = GateSpec("x", "is.sharpe", ">", 0, "exploratory_backtest", "quality", "why")
    p = dataclasses.replace(DEFAULT_POLICY, policy_id="t", gates=(g,))
    assert [x.gate for x in p.for_stage("paper_trading")] == ["x"]

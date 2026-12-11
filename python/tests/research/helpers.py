"""Builders for research contracts used in tests (SYNTHETIC references)."""

from __future__ import annotations

from typing import Any

from quantlab.common.provenance import provenance
from quantlab.contracts import from_payload
from quantlab.contracts.generated.experiment_definition_schema import ExperimentDefinition
from quantlab.contracts.generated.experiment_result_schema import ExperimentResult
from quantlab.contracts.generated.hypothesis_schema import Hypothesis
from quantlab.contracts.generated.research_finding_schema import ResearchFinding

SPOT = {
    "symbol": "BTCUSDT",
    "base_asset": "BTC",
    "quote_asset": "USDT",
    "venue": "binance",
    "market_type": "spot",
}
FAKE_REF = {
    "dataset_id": "candles.binance.spot.BTCUSDT.1h",
    "dataset_version": 1,
    "content_hash": "0" * 64,
    "uri": "normalized/candles.binance.spot.BTCUSDT.1h/v00001/data.parquet",
}


def definition(**over: Any) -> ExperimentDefinition:
    p: dict[str, Any] = {
        "schema_version": "1.0.0",
        "experiment_id": "exp_test",
        "hypothesis_id": "hyp_test",
        "method": "conditional_forward_returns",
        "datasets": [FAKE_REF],
        "instrument": SPOT,
        "timeframe": "1h",
        "time_range": {"start": "2023-01-01T00:00:00Z", "end": "2024-01-01T00:00:00Z"},
        "feature_refs": ["roc_24@1"],
        "condition": "roc_24 > 0",
        "label_definition": "log_return",
        "horizons_bars": [1, 4],
        "baseline": "complement",
        "statistical_test": {
            "name": "hac_t",
            "alpha": 0.05,
            "alternative": "two-sided",
            "multiple_testing_correction": "holm",
        },
        "overlap_handling": "newey_west",
        "random_seed": 1,
        "code_ref": "test",
        "provenance": provenance("engine03.research", "1.0.0"),
        "analysis": {
            "split_by": ["year"],
            "n_bootstrap": 200,
            "ci_level": 0.95,
            "min_sample_size": 30,
            "decision_rule": {
                "primary_horizons": [1, 4],
                "min_effect_size": 0.05,
                "min_sign_consistency": 0.5,
            },
        },
    }
    p.update(over)
    return from_payload(ExperimentDefinition, p)


def hypothesis(**over: Any) -> Hypothesis:
    p: dict[str, Any] = {
        "schema_version": "1.0.0",
        "hypothesis_id": "hyp_test",
        "question_id": "rq_test",
        "statement": "Positive 24h momentum is associated with higher forward returns.",
        "null_hypothesis": "Forward returns after positive momentum are not different.",
        "alternative_hypothesis": "Forward returns after positive momentum differ.",
        "variables": [{"name": "momentum", "definition": "roc_24 > 0", "feature_ref": "roc_24@1"}],
        "horizons": ["1h", "4h"],
        "expected_direction": "two_sided",
        "falsification_criteria": "Not significant after Holm correction.",
        "status": "proposed",
        "origin": "human",
        "ai_output_id": None,
        "review_status": "reviewed",
        "provenance": provenance("engine03.research", "1.0.0"),
    }
    p.update(over)
    return from_payload(Hypothesis, p)


def stat_test(h: int, **over: Any) -> dict[str, Any]:
    t: dict[str, Any] = {
        "name": "hac_t:diff_mean",
        "horizon_bars": h,
        "statistic": 3.0,
        "p_value": 0.001,
        "p_value_adjusted": 0.002,
        "effect_size": 0.2,
        "effect_size_name": "hedges_g",
        "ci_low": 0.001,
        "ci_high": 0.003,
        "ci_level": 0.95,
        "n_treatment": 500,
        "n_baseline": 900,
        "treatment_mean": 0.002,
        "baseline_mean": 0.0,
        "significant_after_correction": True,
    }
    t.update(over)
    return t


def result(tests: list[dict[str, Any]], **over: Any) -> ExperimentResult:
    p: dict[str, Any] = {
        "schema_version": "1.0.0",
        "result_id": "res_test",
        "experiment_id": "exp_test",
        "run_id": "run_test",
        "code_commit": None,
        "started_at": "2026-12-11T00:00:00Z",
        "finished_at": "2026-12-11T00:00:01Z",
        "status": "completed",
        "error": None,
        "sample_size": 1400,
        "tests": tests,
        "warnings": [],
        "artifacts": [],
        "dataset_hashes": ["0" * 64],
        "provenance": provenance("engine03.research", "1.0.0"),
    }
    p.update(over)
    return from_payload(ExperimentResult, p)


def finding(**over: Any) -> ResearchFinding:
    p: dict[str, Any] = {
        "schema_version": "1.0.0",
        "finding_id": "fnd_test",
        "hypothesis_id": "hyp_test",
        "experiment_result_ids": ["res_test"],
        "conclusion": "accepted",
        "summary": "Positive momentum is associated with higher forward returns.",
        "evidence_type": "correlational",
        "limitations": [],
        "periods_tested": [],
        "regimes_tested": [],
        "critique_ids": [],
        "decided_by": {"type": "human", "id": "alice"},
        "review_status": "reviewed",
        "provenance": provenance("engine03.research", "1.0.0"),
    }
    p.update(over)
    return from_payload(ResearchFinding, p)

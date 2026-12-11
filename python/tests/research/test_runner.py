"""Experiment runner: reproducibility and failure capture (pure, SYNTHETIC inputs)."""

from __future__ import annotations

from datetime import UTC, datetime

from quantlab.research.frames import MarketInputs
from quantlab.research.runner import results_hash, run_experiment
from tests.research.helpers import definition
from tests.research.synthetic import synthetic_candles, to_4h


def _inputs() -> MarketInputs:
    c = synthetic_candles(9000, seed=21)
    return MarketInputs("1h", c, {"4h": to_4h(c)})


def test_same_definition_same_data_identical_numbers() -> None:
    d = definition(
        feature_refs=["roc_24@1", "h4_dist_sma_50@1"],
        condition="roc_24 > 0 and h4_dist_sma_50 > 0",
        horizons_bars=[1, 4, 24],
        statistical_test={
            "name": "block_bootstrap",
            "alpha": 0.05,
            "alternative": "two-sided",
            "multiple_testing_correction": "benjamini_hochberg",
        },
        overlap_handling="block_bootstrap",
        random_seed=99,
    )
    a = run_experiment(d, _inputs(), run_id="run_a")
    b = run_experiment(d, _inputs(), run_id="run_b")
    assert a.result.status == b.result.status == "completed"
    assert a.result.tests == b.result.tests
    assert a.metrics == b.metrics
    assert (
        a.results_hash
        == b.results_hash
        == results_hash([t.model_dump(mode="json") for t in a.result.tests], a.metrics)
    )
    assert a.result.run_id != b.result.run_id
    assert [h.root for h in a.result.dataset_hashes] == ["0" * 64]
    # a different seed changes the bootstrap numbers (seed is really used)
    c = run_experiment(d.model_copy(update={"random_seed": 100}), _inputs(), run_id="run_c")
    assert c.results_hash != a.results_hash


def test_failures_are_recorded_not_raised() -> None:
    d = definition(condition="not_a_feature > 0")
    out = run_experiment(d, _inputs(), run_id="run_f")
    assert out.result.status == "failed"
    assert out.result.error is not None and "unknown columns" in out.result.error
    assert out.result.tests == [] and out.results_hash is None

    def broken() -> MarketInputs:
        raise OSError("dataset file missing")

    out = run_experiment(definition(), broken, run_id="run_g")
    assert out.result.status == "failed" and "OSError" in (out.result.error or "")
    out = run_experiment(definition(method="classification_baseline"), _inputs(), run_id="r")
    assert out.result.status == "failed" and "not implemented" in (out.result.error or "")


def test_event_study_method_with_condition_onsets() -> None:
    d = definition(
        method="event_study",
        feature_refs=["vol_expansion_flag@1"],
        condition="vol_expansion_flag == 1",
        label_definition="car_log_return; pre=12; n_random=20",
        horizons_bars=[1, 6],
        baseline="matched_random_times",
        statistical_test={
            "name": "event_t",
            "alpha": 0.05,
            "alternative": "two-sided",
            "multiple_testing_correction": "holm",
        },
        overlap_handling="none",
    )
    out = run_experiment(d, _inputs(), run_id="run_e")
    assert out.result.status == "completed", out.result.error
    assert out.result.sample_size > 3
    assert {t.horizon_bars for t in out.result.tests} == {1, 6}
    times = "event_times: 2023-03-01T10:30:00Z, 2023-05-01T00:00:00Z"
    out2 = run_experiment(d.model_copy(update={"condition": times}), _inputs(), run_id="r2")
    assert out2.result.status == "completed" and out2.result.sample_size == 2
    assert out2.result.started_at <= datetime.now(UTC)

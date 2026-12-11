"""End-to-end knowledge-base workflow on a temporary PostgreSQL database (SYNTHETIC data)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import psycopg
import pytest

from quantlab.common import contract_store
from quantlab.common.datasets import DatasetStore
from quantlab.contracts.generated.experiment_definition_schema import ExperimentDefinition
from quantlab.contracts.generated.experiment_result_schema import ExperimentResult
from quantlab.contracts.generated.research_finding_schema import ResearchFinding
from quantlab.news.pit import build_event_study_request
from quantlab.research import report, service, specs
from quantlab.research import repository as repo
from quantlab.research.decision import RULE_ID
from quantlab.research.lifecycle import IllegalTransitionError
from quantlab.research.repository import Actor, ResearchStateError
from tests.research.helpers import SPOT
from tests.research.synthetic import synthetic_candles

pytestmark = pytest.mark.integration
NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)
ALICE = Actor("human", "alice")
DS_1H = "candles.binance.spot.BTCUSDT.1h"


def _clock() -> datetime:
    return NOW


def _momentum_returns(n: int, effect: float, seed: int) -> np.ndarray:
    """SYNTHETIC returns: bar t+1 gets +effect when the 24-bar momentum at t is positive."""
    rng = np.random.default_rng(seed)
    r = rng.normal(0, 0.004, n)
    logp = np.zeros(n)
    for t in range(n):
        logp[t] = (logp[t - 1] if t else 0.0) + r[t]
        if t >= 24 and t + 1 < n and logp[t] - logp[t - 24] > 0:
            r[t + 1] += effect
    return r


@pytest.fixture
def store(db: psycopg.Connection[Any], tmp_path: Path) -> DatasetStore:
    s = DatasetStore(tmp_path)
    c = synthetic_candles(5000, returns=_momentum_returns(5000, 0.0015, 3))
    s.write(
        db,
        dataset_id=DS_1H,
        dataset_kind="candles",
        layer="normalized",
        frame=c,
        schema_version="candles/1",
        sort_by=["open_time"],
        time_column="open_time",
        instrument_id="binance:spot:BTCUSDT",
        timeframe="1h",
        metadata={"synthetic": True},
    )
    return s


def _question(db: psycopg.Connection[Any], title: str = "Does momentum persist?") -> str:
    q = specs.make_question(
        title=title,
        description="SYNTHETIC test question",
        observation="Momentum seemed to persist in the synthetic series.",
        tags=["momentum", "synthetic"],
        created_at=NOW,
    )
    repo.add_question(db, q, ALICE)
    return q.question_id


def _hypothesis(db: psycopg.Connection[Any], qid: str, **over: Any) -> str:
    spec = {
        "question_id": qid,
        "statement": "Positive 24h momentum is associated with higher 1h/4h forward returns.",
        "null_hypothesis": "Mean forward returns after positive momentum are not higher.",
        "alternative_hypothesis": "Mean forward returns after positive momentum are higher.",
        "variables": [{"name": "momentum", "definition": "roc_24 > 0", "feature_ref": "roc_24@1"}],
        "horizons": ["1h", "4h"],
        "expected_direction": "positive",
        "falsification_criteria": "Holm-corrected HAC tests not significant.",
        **over,
    }
    h = specs.hypothesis_from_spec(spec, created_at=NOW)
    repo.add_hypothesis(db, h, ALICE)
    return h.hypothesis_id


def _experiment(
    db: psycopg.Connection[Any], store: DatasetStore, hid: str, **over: Any
) -> ExperimentDefinition:
    spec = {
        "hypothesis_id": hid,
        "method": "conditional_forward_returns",
        "instrument": SPOT,
        "timeframe": "1h",
        "time_range": {"start": "2023-01-01T00:00:00Z", "end": "2023-08-01T00:00:00Z"},
        "datasets": [DS_1H],
        "feature_refs": ["roc_24@1"],
        "condition": "roc_24 > 0",
        "baseline": "complement",
        "label_definition": "log_return",
        "horizons_bars": [1, 4],
        "statistical_test": {
            "name": "hac_t",
            "alpha": 0.05,
            "alternative": "greater",
            "multiple_testing_correction": "holm",
        },
        "overlap_handling": "newey_west",
        "random_seed": 5,
        "analysis": {
            "split_by": ["quarter"],
            "n_bootstrap": 300,
            "ci_level": 0.95,
            "min_sample_size": 30,
            "decision_rule": {
                "primary_horizons": [1],
                "min_effect_size": 0.05,
                "min_sign_consistency": 0.5,
            },
        },
        **over,
    }
    d = specs.experiment_from_spec(db, store, spec, created_at=NOW)
    repo.register_experiment(db, d, ALICE)
    return d


def _raises_db(db: psycopg.Connection[Any], sql: str, params: tuple[Any, ...]) -> None:
    with pytest.raises(psycopg.errors.RaiseException), db.transaction():
        db.execute(sql, params)


def test_full_lifecycle_planted_effect_accepted(
    db: psycopg.Connection[Any], store: DatasetStore
) -> None:
    qid = _question(db)
    hid = _hypothesis(db, qid)
    assert repo.get_question(db, qid).status == "in_progress"  # type: ignore[union-attr]
    with pytest.raises(ResearchStateError, match="stage 'proposed'"):
        service.decide(db, hid, decider=ALICE, conclusion="accepted")
    d = _experiment(db, store, hid)
    assert repo.require_hypothesis(db, hid).stage == "experiment_defined"
    assert d.datasets[0].dataset_version == 1
    assert contract_store.get(db, ExperimentDefinition, d.experiment_id) is not None
    # pre-registration is immutable: same id, other definition -> refused
    changed = d.model_copy(update={"condition": "roc_24 > 0.01"})
    with pytest.raises(ResearchStateError, match="immutable"):
        repo.register_experiment(db, changed, ALICE)
    assert repo.register_experiment(db, d, ALICE) is False

    run1 = service.run_and_record(db, store, d.experiment_id, clock=_clock)
    assert run1.result.status == "completed", run1.result.error
    assert repo.require_hypothesis(db, hid).stage == "evaluated"
    info = repo.run_info(db, run1.result.run_id)
    assert info is not None and info["status"] == "completed"
    assert info["dataset_hashes"] == [d.datasets[0].content_hash]
    assert len(repo.metrics_for(db, run1.result.run_id)) > 20
    stored = contract_store.get(db, ExperimentResult, run1.result.result_id)
    assert stored is not None and stored.tests == run1.result.tests

    # reproducibility through the store (hash-verified data, same seed) -> identical numbers
    run2 = service.run_and_record(db, store, d.experiment_id, clock=_clock)
    assert run2.results_hash == run1.results_hash
    assert run2.result.tests == run1.result.tests
    assert repo.metrics_for(db, run2.result.run_id) == repo.metrics_for(db, run1.result.run_id)

    with pytest.raises(ResearchStateError, match="stage 'evaluated'"):
        service.decide(db, hid, decider=Actor("system", RULE_ID))
    crit = service.critique(db, "result", run2.result.result_id, clock=_clock)
    assert crit.critic == "deterministic" and crit.overall != "blocking"
    assert repo.require_hypothesis(db, hid).stage == "critiqued"

    with pytest.raises(ResearchStateError, match="AI cannot decide"):
        service.decide(db, hid, decider=Actor("ai", "claude"), conclusion="accepted")
    finding = service.decide(db, hid, decider=Actor("system", RULE_ID), clock=_clock)
    assert finding.conclusion == "accepted"
    assert finding.decided_by.type == "rule" and finding.review_status == "draft"
    assert finding.evidence_type == "correlational"
    assert any("no causal claim" in x for x in finding.limitations)
    assert repo.require_hypothesis(db, hid).stage == "accepted"
    assert repo.get_question(db, qid).status == "answered"  # type: ignore[union-attr]
    assert contract_store.get(db, ResearchFinding, finding.finding_id) is not None
    audit = db.execute(
        "SELECT actor_type, action FROM audit_logs WHERE subject_id=%s", (finding.finding_id,)
    ).fetchone()
    assert audit == {"actor_type": "system", "action": "research.finding.accepted"}
    # terminal: nothing can move an accepted hypothesis
    with pytest.raises(IllegalTransitionError):
        repo.set_hypothesis_stage(db, hid, "experiment_defined", ALICE)

    # search: what survived / by tag / feature / text
    assert [r["hypothesis_id"] for r in repo.search(db, status="accepted")] == [hid]
    assert repo.search(db, tag="momentum")[0]["conclusion"] == "accepted"
    assert repo.search(db, feature="roc_24")[0]["runs_completed"] == 2
    assert repo.search(db, text="persist")[0]["hypothesis_id"] == hid
    assert repo.search(db, feature="realized_vol_24") == []

    # reports use stored numbers only
    md = report.experiment_report(db, d.experiment_id)
    t = run1.result.tests[0]
    assert f"{t.p_value:.4g}" in md and f"{t.effect_size:.4g}" in md
    assert d.datasets[0].content_hash in md
    fmd = report.finding_report(db, finding.finding_id)
    assert "ACCEPTED" in fmd and "correlational" in fmd
    art = repo.store_artifact(
        db, owner_type="finding", owner_id=finding.finding_id, kind="report_markdown", content=fmd
    )
    assert art == repo.store_artifact(
        db, owner_type="finding", owner_id=finding.finding_id, kind="report_markdown", content=fmd
    )

    # retention: knowledge-base records are immutable / undeletable
    _raises_db(db, "UPDATE experiments SET method='x' WHERE experiment_id=%s", (d.experiment_id,))
    _raises_db(db, "DELETE FROM experiment_runs WHERE run_id=%s", (run1.result.run_id,))
    _raises_db(db, "UPDATE experiment_runs SET error='x' WHERE run_id=%s", (run1.result.run_id,))
    _raises_db(db, "DELETE FROM research_findings WHERE finding_id=%s", (finding.finding_id,))
    _raises_db(db, "DELETE FROM hypotheses WHERE hypothesis_id=%s", (hid,))


def test_failed_runs_are_retained_and_block_decisions(
    db: psycopg.Connection[Any], store: DatasetStore
) -> None:
    hid = _hypothesis(db, _question(db, "Failing question"))
    d = _experiment(db, store, hid, condition="roc_24 > 0 and bogus > 1")
    out = service.run_and_record(db, store, d.experiment_id, clock=_clock)
    assert out.result.status == "failed"
    assert "bogus" in (out.result.error or "")
    assert repo.require_hypothesis(db, hid).stage == "experiment_defined"
    assert repo.results_for(db, d.experiment_id)[0].status == "failed"
    assert [r["hypothesis_id"] for r in repo.search(db, status="failed")] == [hid]
    crit = service.critique(db, "result", out.result.result_id, clock=_clock)
    assert crit.overall == "blocking"
    assert any("condition_ref" in i.description for i in crit.issues)
    with pytest.raises(ResearchStateError):
        service.decide(db, hid, decider=ALICE, conclusion="inconclusive")


def test_human_decisions_are_gated(db: psycopg.Connection[Any], store: DatasetStore) -> None:
    # the planted effect is positive; a hypothesis expecting a negative effect finds nothing
    hid = _hypothesis(db, _question(db, "No-effect question"), expected_direction="negative")
    d = _experiment(
        db,
        store,
        hid,
        statistical_test={
            "name": "hac_t",
            "alpha": 0.05,
            "alternative": "less",
            "multiple_testing_correction": "holm",
        },
    )
    run = service.run_and_record(db, store, d.experiment_id, clock=_clock)
    assert run.result.status == "completed"
    assert not any(t.significant_after_correction for t in run.result.tests)
    service.critique(db, "result", run.result.result_id, clock=_clock)
    with pytest.raises(ResearchStateError, match="no test is significant"):
        service.decide(db, hid, decider=ALICE, conclusion="accepted")
    with pytest.raises(ResearchStateError, match="deterministic critic"):
        service.decide(
            db,
            hid,
            decider=ALICE,
            conclusion="inconclusive",
            summary="Momentum causes volatility because traders chase it.",
        )
    f = service.decide(
        db,
        hid,
        decider=ALICE,
        conclusion="inconclusive",
        summary="Momentum is not associated with lower forward returns.",
        limitations=["Synthetic data only."],
    )
    assert f.decided_by.type == "human" and f.review_status == "reviewed"
    assert "Synthetic data only." in f.limitations
    crits = repo.critiques_for(db, "finding", f.finding_id)
    assert crits and crits[0].overall != "blocking"


def test_ai_hypothesis_requires_human_review(
    db: psycopg.Connection[Any], store: DatasetStore
) -> None:
    qid = _question(db, "AI question")
    h = specs.hypothesis_from_spec(
        {
            "question_id": qid,
            "statement": "AI-drafted: momentum is associated with returns.",
            "null_hypothesis": "No association.",
            "alternative_hypothesis": "Positive association.",
            "variables": [{"name": "m", "definition": "roc_24", "feature_ref": "roc_24@1"}],
            "horizons": ["1h"],
            "expected_direction": "positive",
            "falsification_criteria": "Not significant.",
        },
        created_at=NOW,
    ).model_copy(update={"origin": "ai", "ai_output_id": "aio_1", "review_status": "draft"})
    repo.add_hypothesis(db, h, Actor("ai", "claude"))
    with pytest.raises(ResearchStateError, match="reviewed by a human"):
        _experiment(db, store, h.hypothesis_id)
    with pytest.raises(ResearchStateError, match="only a human"):
        repo.review_hypothesis(db, h.hypothesis_id, Actor("ai", "claude"), "reviewed")
    repo.review_hypothesis(db, h.hypothesis_id, ALICE, "reviewed", "looks testable")
    _experiment(db, store, h.hypothesis_id)
    assert repo.require_hypothesis(db, h.hypothesis_id).stage == "experiment_defined"


def test_event_study_from_engine02_request(
    db: psycopg.Connection[Any], store: DatasetStore
) -> None:
    hid = _hypothesis(db, _question(db, "Event question"))
    times = [datetime(2023, 3, 1, 14, 30, tzinfo=UTC) + timedelta(days=9 * i) for i in range(12)]
    ids = []
    for i, t in enumerate(times):
        req = build_event_study_request(
            event_id=f"nev_synthetic_{i}",
            event_time=t,
            alignment="published_at",
            instrument=SPOT,
            timeframe="1h",
            pre_window_bars=12,
            post_window_bars=24,
            created_at=NOW,
        )
        p = req.model_dump(mode="json")
        db.execute(
            """INSERT INTO event_studies (request_id, event_id, event_kind, symbol, market_type,
                   timeframe, event_time, alignment, payload)
               VALUES (%s,%s,'news','BTCUSDT','spot','1h',%s,'published_at',%s)""",
            (req.request_id, req.event_id, t, psycopg.types.json.Jsonb(p)),
        )
        ids.append(req.request_id)
    d = _experiment(
        db,
        store,
        hid,
        method="event_study",
        feature_refs=[],
        condition="event_requests: " + ", ".join(ids),
        baseline="matched_random_times",
        label_definition="car_log_return; pre=12; n_random=30",
        horizons_bars=[1, 24],
        overlap_handling="none",
        statistical_test={
            "name": "event_t",
            "alpha": 0.05,
            "alternative": "two-sided",
            "multiple_testing_correction": "holm",
        },
    )
    out = service.run_and_record(db, store, d.experiment_id, clock=_clock)
    assert out.result.status == "completed", out.result.error
    assert out.result.sample_size == 12
    row = db.execute(
        "SELECT status, result_ref FROM event_studies WHERE request_id=%s", (ids[0],)
    ).fetchone()
    assert row == {"status": "completed", "result_ref": out.result.result_id}
    names = {m.metric for m in repo.metrics_for(db, out.result.run_id)}
    assert {"event.mean_abnormal_pre_drift", "event.mean_abnormal_volume_change"} <= names

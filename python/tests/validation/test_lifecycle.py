"""Integration (temp DB): independent validation runs, persistence, promotion lifecycle, AI/human
rules at code + schema + DB level, permissions consumed by the risk guard, revocation.

All market data and strategies are SYNTHETIC (``tests/validation/synthetic.py``); they are
written to the per-session temporary database / a temporary data directory only.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from quantlab.common import contract_store
from quantlab.common.datasets import DatasetStore
from quantlab.contracts import ContractValidationError, from_payload
from quantlab.contracts.generated.common_schema import Actor
from quantlab.contracts.generated.strategy_approval_schema import StrategyApproval
from quantlab.contracts.generated.validation_report_schema import ValidationReport
from quantlab.contracts.generated.validation_request_schema import ValidationRequest
from quantlab.risk import check_permission, create_policy, get_policy
from quantlab.strategy import registry
from quantlab.strategy.data import load_strategy_data
from quantlab.validation import lifecycle
from quantlab.validation.policy import DEFAULT_POLICY, REPORT_STAGES, GatePolicy, GateSpec
from quantlab.validation.runner import make_request
from quantlab.validation.store import (
    ValidationRunError,
    get_report,
    report_metrics,
    run_validation,
    trial_info,
)
from quantlab.validation.walkforward import WalkForwardConfig
from tests.risk.factories import limits_doc
from tests.risk.factories import make_request as make_exec_request
from tests.validation.synthetic import (
    ZERO_COSTS,
    health_report,
    hours,
    make_spec,
    paper_trade,
    synthetic_candles,
    write_datasets,
)

pytestmark = pytest.mark.integration

HUMAN = Actor(type="human", id="alice")
SYSTEM = Actor(type="system", id="engine06.validation")
AI = Actor(type="ai", id="claude")
SMA = {"fast_bars": 12, "slow_bars": 48, "exposure": 0.5}
IS_W = (hours(100), hours(1600))
OOS_W = (hours(1600), hours(2490))
WF = WalkForwardConfig(500, 250, 250, 24)
T0 = datetime(2026, 6, 1, tzinfo=UTC)  # SYNTHETIC decision clock
LENIENT = GatePolicy(
    policy_id="test_lenient",
    version=1,
    gates=(
        GateSpec(
            "min_trades",
            "is.trade_count",
            ">=",
            1,
            "exploratory_backtest",
            "evidence",
            "SYNTHETIC lenient policy to exercise the lifecycle mechanics",
        ),
    ),
    sensitivity_factors=(0.5,),
    leakage_cuts=1,
)


@pytest.fixture
def store(tmp_path: Path) -> DatasetStore:
    return DatasetStore(tmp_path / "data")


@pytest.fixture
def env(db: psycopg.Connection[Any], store: DatasetStore) -> DatasetStore:
    write_datasets(db, store, synthetic_candles(2500, 21, trend_len=300))
    create_policy(db, "valtest", limits_doc(), HUMAN, now=T0 - timedelta(days=10))
    return store


def _register(db: psycopg.Connection[Any], sid: str, **kw: Any) -> Any:
    spec = make_spec(sid, kw.pop("entrypoint", "SynSmaTrend"), kw.pop("params", SMA), **kw)
    registry.register(db, spec, "human:alice")
    return spec


def _request(
    db: psycopg.Connection[Any], store: DatasetStore, spec: Any, stage: str, **kw: Any
) -> ValidationRequest:
    data = load_strategy_data(db, store, spec, end=OOS_W[1])
    return make_request(
        spec,
        kw.pop("datasets", data.dataset_refs),
        stage,
        kw.pop("is_w", IS_W),
        kw.pop("oos_w", OOS_W),
        walk_forward=WF,
        now=T0,
        **kw,
    )


def _report(
    db: psycopg.Connection[Any],
    store: DatasetStore,
    spec: Any,
    stage: str,
    policy: GatePolicy = LENIENT,
    **kw: Any,
) -> ValidationReport:
    out = run_validation(
        db, store, _request(db, store, spec, stage, **kw), policy=policy, actor=SYSTEM, now=T0
    )
    return out.report


def _exec_request(perm: Any, mode: str) -> Any:
    return make_exec_request(
        strategy={
            "strategy_id": perm.strategy.strategy_id,
            "strategy_version": perm.strategy.strategy_version,
        },
        permission_id=perm.permission_id,
        mode=mode,
    )


def _perm_checks(
    db: psycopg.Connection[Any], perm_id: str, mode: str, now: datetime, live: bool
) -> dict[str, bool]:
    perm = lifecycle.get_permission(db, perm_id)
    assert perm is not None
    approval = lifecycle.get_approval(db, perm.approval_id)
    policy = get_policy(db, perm.risk_policy_id, perm.risk_policy_version)
    assert policy is not None
    checks = check_permission(
        _exec_request(perm, mode), perm, approval, policy, now=now, live_trading_enabled=live
    )
    return {c.check: c.passed for c in checks}


# --------------------------------------------------------------------------- persistence
def test_run_validation_persists_and_publishes(
    db: psycopg.Connection[Any], env: DatasetStore
) -> None:
    spec = _register(db, "SYN-050")
    rep = _report(db, env, spec, "walk_forward_validation", policy=DEFAULT_POLICY)
    row = db.execute(
        "SELECT * FROM validation_runs WHERE report_id=%s", (rep.report_id,)
    ).fetchone()
    assert row is not None and row["status"] == "completed" and row["decision"] == rep.decision
    assert row["gate_policy_hash"] == DEFAULT_POLICY.content_hash and row["oos_evaluated"]
    metrics = report_metrics(db, rep.report_id)
    assert {
        "is.sharpe",
        "oos.sharpe",
        "wf.folds",
        "stress.x2.net_return",
        "oos.cvar95_daily",
        "is.deflated_sharpe",
        "sensitivity.share_positive",
    } <= set(metrics)
    assert get_report(db, rep.report_id) == rep
    assert contract_store.get(db, ValidationReport, rep.report_id) == rep
    assert contract_store.get(db, ValidationRequest, rep.request_id) is not None
    audit = db.execute(
        "SELECT action FROM audit_logs WHERE subject_id=%s ORDER BY audit_id", ("SYN-050@1.0.0",)
    ).fetchall()
    assert {"validation_split_declared", "validation_report_created"} <= {
        a["action"] for a in audit
    }
    split = db.execute("SELECT * FROM validation_splits WHERE strategy_id='SYN-050'").fetchone()
    assert split is not None and split["oos_start"] == OOS_W[0]
    # dataset refs verified (real SHA-256 of the stored files), no blocking leakage
    checks = {c.gate: c for c in rep.leakage_checks}
    assert checks["dataset_hashes_verified"].passed
    assert checks["future_perturbation_features"].passed
    with pytest.raises(psycopg.errors.RaiseException):
        db.execute(
            "UPDATE validation_runs SET decision='pass' WHERE report_id=%s", (rep.report_id,)
        )


def test_changed_split_is_a_blocking_finding(
    db: psycopg.Connection[Any], env: DatasetStore
) -> None:
    spec = _register(db, "SYN-051")
    _report(db, env, spec, "exploratory_backtest")
    moved = _report(
        db,
        env,
        spec,
        "methodology_review",
        policy=DEFAULT_POLICY,
        oos_w=(hours(1500), hours(2490)),
        is_w=(hours(100), hours(1500)),
    )
    by = {c.gate: c for c in moved.leakage_checks}
    assert not by["split_predeclared"].passed
    assert moved.decision == "fail"


def test_parameter_search_over_oos_is_blocking(
    db: psycopg.Connection[Any], env: DatasetStore
) -> None:
    spec = _register(db, "SYN-052")
    db.execute(
        """INSERT INTO parameter_searches (search_id, strategy_id, version, method, space, engine,
               time_start, time_end, objective, status, created_by)
           VALUES ('ps_syn', 'SYN-052', '1.0.0', 'grid', %s, 'vectorized', %s, %s, 'sharpe',
                   'completed', 'system:test')""",
        (Jsonb({"fast_bars": [6, 12]}), hours(0), hours(2490)),
    )
    rep = _report(db, env, spec, "methodology_review", policy=DEFAULT_POLICY)
    by = {c.gate: c for c in rep.leakage_checks}
    assert not by["oos_disjoint_from_parameter_selection"].passed
    assert rep.decision == "fail"


def test_dataset_hash_mismatch_fails(db: psycopg.Connection[Any], env: DatasetStore) -> None:
    spec = _register(db, "SYN-053")
    data = load_strategy_data(db, env, spec, end=OOS_W[1])
    forged = [
        dict(r, content_hash="f" * 64) if r["dataset_id"].endswith(".1h") else r
        for r in data.dataset_refs
    ]
    rep = _report(db, env, spec, "exploratory_backtest", policy=DEFAULT_POLICY, datasets=forged)
    assert not {g.gate: g for g in rep.gates}["datasets_verified"].passed
    assert rep.decision == "fail"


def test_failed_run_is_recorded(
    db: psycopg.Connection[Any], env: DatasetStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = _register(db, "SYN-054")
    req = _request(db, env, spec, "out_of_sample_validation")

    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("SYNTHETIC engine failure")

    monkeypatch.setattr("quantlab.validation.store.validate", boom)
    with pytest.raises(ValidationRunError) as err:
        run_validation(db, env, req, policy=LENIENT, actor=SYSTEM, now=T0)
    row = db.execute(
        "SELECT status, error FROM validation_runs WHERE report_id=%s", (err.value.report_id,)
    ).fetchone()
    assert row is not None and row["status"] == "failed" and row["error"]


def test_trial_disclosure_from_engine05_candidate(
    db: psycopg.Connection[Any], env: DatasetStore
) -> None:
    from quantlab.strategy.candidates import create_candidate  # noqa: PLC0415
    from quantlab.strategy.runs import build_request, execute  # noqa: PLC0415

    spec = _register(db, "SYN-055")
    assert trial_info(db, "SYN-055", "1.0.0", None).n_trials is None
    data = load_strategy_data(db, env, spec, end=IS_W[1])
    run = execute(db, env, build_request(spec, data, *IS_W), data=data, store_artifacts=False)
    cand = create_candidate(db, "SYN-055", "1.0.0", [run.run_id])
    info = trial_info(db, "SYN-055", "1.0.0", cand.candidate_id)
    assert info.n_trials == cand.parameter_trials and "candidate" in info.source
    rep = _report(
        db, env, spec, "methodology_review", policy=DEFAULT_POLICY, candidate_id=cand.candidate_id
    )
    assert {g.gate: g for g in rep.gates}["parameter_trials_disclosed"].passed
    # Engine 05's exploration over the IS window is not an OOS contamination
    assert {c.gate: c for c in rep.leakage_checks}["oos_not_viewed_in_exploration"].passed


# --------------------------------------------------------------------------- lifecycle
def test_full_promotion_path_permissions_and_revocation(
    db: psycopg.Connection[Any], env: DatasetStore
) -> None:
    spec = _register(db, "SYN-060")
    sid, ver = spec.strategy_id, spec.version
    rp = ("valtest", None)
    paper_perm = None
    for k, stage in enumerate(REPORT_STAGES):
        rep = _report(db, env, spec, stage)
        assert rep.decision == "pass"
        t = lifecycle.apply_report(
            db,
            rep.report_id,
            actor=SYSTEM,
            gate_policy=LENIENT,
            risk_policy=rp if stage == "paper_trading" else None,
            now=T0 + timedelta(minutes=k),
        )
        assert t.approval.stage_to == stage and t.approval.approver.type == "system"
        paper_perm = t.permission
    assert lifecycle.current_stage(db, sid, ver).stage == "paper_trading"
    # paper permission issued automatically, accepted by the risk guard's permission check
    assert paper_perm is not None and paper_perm.mode == "paper" and not paper_perm.revoked
    now = T0 + timedelta(days=1)
    checks = _perm_checks(db, paper_perm.permission_id, "paper", now, live=False)
    assert all(checks.values()), checks
    # no live permission without human approval; system / AI cannot do the human stages
    for actor in (SYSTEM, AI):
        with pytest.raises(lifecycle.LifecycleError):
            lifecycle.approve(db, sid, ver, "human_approval", actor, "try", now=now)
    # insufficient paper evidence -> refused (assessment recorded)
    with pytest.raises(lifecycle.LifecycleError, match="paper-trading evidence"):
        lifecycle.approve(db, sid, ver, "human_approval", HUMAN, "too early", now=now)
    # Engine 07 publishes paper outcomes + health reports (SYNTHETIC)
    since = T0 + timedelta(minutes=5)
    for i in range(25):
        contract_store.publish(
            db, paper_trade(sid, ver, i, since + timedelta(hours=10 * i + 1), 0.5 + (i % 3) - 1)
        )
    for w in range(5):
        contract_store.publish(
            db,
            health_report(
                sid, ver, w, since + timedelta(days=7 * w), since + timedelta(days=7 * (w + 1))
            ),
        )
    t = lifecycle.approve(
        db,
        sid,
        ver,
        "human_approval",
        HUMAN,
        "35 days of healthy paper trading",
        now=T0 + timedelta(days=36),
    )
    assert t.approval.stage_to == "human_approval" and t.permission is None
    # live eligibility: human only, then a live permission
    later = T0 + timedelta(days=37)
    with pytest.raises(lifecycle.LifecycleError):
        lifecycle.approve(
            db, sid, ver, "controlled_live_eligible", SYSTEM, "x", risk_policy=rp, now=later
        )
    t = lifecycle.approve(
        db, sid, ver, "controlled_live_eligible", HUMAN, "reviewed", risk_policy=rp, now=later
    )
    live = t.permission
    assert live is not None and live.mode == "live"
    checks = _perm_checks(db, live.permission_id, "live", later + timedelta(hours=1), live=True)
    assert all(checks.values()), checks
    off = _perm_checks(db, live.permission_id, "live", later + timedelta(hours=1), live=False)
    assert [k for k, v in off.items() if not v] == ["live_trading_enabled"]
    # AI may pause (safer): every permission is revoked and the guard rejects it
    p = lifecycle.pause(db, sid, ver, AI, "anomaly flagged", now=later + timedelta(hours=2))
    assert set(p.revoked) == {paper_perm.permission_id, live.permission_id}
    revoked = lifecycle.get_permission(db, live.permission_id)
    assert revoked is not None and revoked.revoked and revoked.revoked_reason
    assert not _perm_checks(db, live.permission_id, "live", later + timedelta(hours=3), True)[
        "permission_not_revoked"
    ]
    assert (
        lifecycle.list_permissions(db, sid, ver, active_only=True, now=later + timedelta(hours=3))
        == []
    )
    # only a human resumes - back to the paused-from stage with a fresh live permission
    with pytest.raises(lifecycle.LifecycleError):
        lifecycle.resume(db, sid, ver, AI, "resume", risk_policy=rp)
    r = lifecycle.resume(
        db, sid, ver, HUMAN, "false alarm", risk_policy=rp, now=later + timedelta(hours=4)
    )
    assert r.approval.stage_to == "controlled_live_eligible" and r.permission is not None
    # retire: terminal, revokes
    ret = lifecycle.retire(db, sid, ver, SYSTEM, "decommissioned", now=later + timedelta(hours=5))
    assert r.permission.permission_id in ret.revoked
    with pytest.raises(lifecycle.LifecycleError):
        lifecycle.pause(db, sid, ver, HUMAN, "x")
    hist = lifecycle.history(db, sid, ver)
    assert [h.stage_to for h in hist][-4:] == [
        "controlled_live_eligible",
        "paused",
        "controlled_live_eligible",
        "retired",
    ]
    actions = {
        r["action"]
        for r in db.execute(
            "SELECT action FROM audit_logs WHERE subject_id=%s OR subject_type='trading_permission'",
            (f"{sid}@{ver}",),
        ).fetchall()
    }
    assert {
        "strategy_approved",
        "strategy_paused",
        "strategy_rejected",
        "trading_permission_granted",
        "trading_permission_revoked",
        "paper_evidence_assessed",
    } <= actions


def test_no_stage_skipping(db: psycopg.Connection[Any], env: DatasetStore) -> None:
    spec = _register(db, "SYN-061")
    mr = _report(db, env, spec, "methodology_review")
    with pytest.raises(lifecycle.LifecycleError, match="cannot be skipped"):
        lifecycle.approve(
            db,
            "SYN-061",
            "1.0.0",
            "methodology_review",
            SYSTEM,
            "skip",
            report_id=mr.report_id,
            gate_policy=LENIENT,
        )
    # direct SQL cannot skip either (DB trigger)
    with pytest.raises(psycopg.errors.RaiseException, match="skips or reverses"), db.transaction():
        _insert_approval(
            db,
            "SYN-061",
            1,
            "research_candidate",
            "methodology_review",
            "approved",
            "system",
            mr.report_id,
        )
    # a report for another stage cannot be used
    eb_wrong = _report(db, env, spec, "methodology_review")
    with pytest.raises(lifecycle.LifecycleError, match="is for stage"):
        lifecycle.approve(
            db,
            "SYN-061",
            "1.0.0",
            "exploratory_backtest",
            SYSTEM,
            "x",
            report_id=eb_wrong.report_id,
            gate_policy=LENIENT,
        )


def _insert_approval(  # noqa: PLR0917
    db: psycopg.Connection[Any],
    sid: str,
    seq: int,
    stage_from: str,
    stage_to: str,
    decision: str,
    approver: str,
    report_id: str | None,
    version: str = "1.0.0",
) -> None:
    db.execute(
        """INSERT INTO strategy_approvals (approval_id, strategy_id, version, seq, stage_from,
               stage_to, decision, validation_report_id, approver_type, approver_id, reason,
               decided_at, payload)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'x','direct sql',now(),'{}'::jsonb)""",
        (
            f"appr_sql_{sid}_{seq}_{stage_to}",
            sid,
            version,
            seq,
            stage_from,
            stage_to,
            decision,
            report_id,
            approver,
        ),
    )


def test_ai_can_never_approve(db: psycopg.Connection[Any], env: DatasetStore) -> None:
    spec = _register(db, "SYN-062")
    eb = _report(db, env, spec, "exploratory_backtest")
    # code
    with pytest.raises(lifecycle.LifecycleError, match="AI"):
        lifecycle.approve(
            db,
            "SYN-062",
            "1.0.0",
            "exploratory_backtest",
            AI,
            "ai says ok",
            report_id=eb.report_id,
            gate_policy=LENIENT,
        )
    with pytest.raises(lifecycle.LifecycleError):
        lifecycle.reject(db, "SYN-062", "1.0.0", AI, "ai rejects")
    # schema
    with pytest.raises(ContractValidationError):
        from_payload(
            StrategyApproval,
            {
                "schema_version": "1.0.0",
                "approval_id": "a",
                "strategy": {"strategy_id": "SYN-062", "strategy_version": "1.0.0"},
                "stage_from": "research_candidate",
                "stage_to": "exploratory_backtest",
                "decision": "approved",
                "validation_report_id": eb.report_id,
                "approver": {"type": "ai", "id": "claude"},
                "reason": "x",
                "decided_at": "2026-06-01T00:00:00Z",
                "provenance": {
                    "producer": "x",
                    "producer_version": "1.0.0",
                    "created_at": "2026-06-01T00:00:00Z",
                    "sources": [],
                },
            },
        )
    # DB, even with a passing report
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        _insert_approval(
            db,
            "SYN-062",
            1,
            "research_candidate",
            "exploratory_backtest",
            "approved",
            "ai",
            eb.report_id,
        )
    # a human/system can, with the same passing report
    t = lifecycle.approve(
        db,
        "SYN-062",
        "1.0.0",
        "exploratory_backtest",
        SYSTEM,
        "gates passed",
        report_id=eb.report_id,
        gate_policy=LENIENT,
    )
    assert t.approval.decision == "approved"


def test_failing_report_cannot_promote_and_rejects(
    db: psycopg.Connection[Any], env: DatasetStore
) -> None:
    spec = _register(db, "SYN-063", costs=ZERO_COSTS)  # zero-cost backtest
    rep = _report(db, env, spec, "exploratory_backtest", policy=DEFAULT_POLICY)
    assert rep.decision == "fail"
    with pytest.raises(lifecycle.LifecycleError, match="gates failed"):
        lifecycle.approve(
            db,
            "SYN-063",
            "1.0.0",
            "exploratory_backtest",
            HUMAN,
            "override!",
            report_id=rep.report_id,
        )
    with (
        pytest.raises(psycopg.errors.RaiseException, match="passing ValidationReport"),
        db.transaction(),
    ):
        _insert_approval(
            db,
            "SYN-063",
            1,
            "research_candidate",
            "exploratory_backtest",
            "approved",
            "human",
            rep.report_id,
        )
    t = lifecycle.apply_report(db, rep.report_id)
    assert t.approval.stage_to == "rejected" and t.approval.decision == "rejected"
    with pytest.raises(lifecycle.LifecycleError, match="terminal"):
        lifecycle.approve(
            db, "SYN-063", "1.0.0", "exploratory_backtest", HUMAN, "x", report_id=rep.report_id
        )


def test_approval_is_tied_to_exact_version(db: psycopg.Connection[Any], env: DatasetStore) -> None:
    spec = _register(db, "SYN-064")
    registry.derive_version(
        db,
        "SYN-064",
        "1.0.0",
        "1.1.0",
        "SYNTHETIC change",
        "human:alice",
        parameter_changes={"fast_bars": (6, "SYNTHETIC", None)},
    )
    rep = _report(db, env, spec, "exploratory_backtest")  # validates 1.0.0
    with pytest.raises(lifecycle.LifecycleError, match=r"validates SYN-064@1\.0\.0"):
        lifecycle.approve(
            db,
            "SYN-064",
            "1.1.0",
            "exploratory_backtest",
            SYSTEM,
            "wrong version",
            report_id=rep.report_id,
            gate_policy=LENIENT,
        )
    with pytest.raises(psycopg.errors.RaiseException), db.transaction():
        _insert_approval(
            db,
            "SYN-064",
            1,
            "research_candidate",
            "exploratory_backtest",
            "approved",
            "system",
            rep.report_id,
            version="1.1.0",
        )
    assert lifecycle.current_stage(db, "SYN-064", "1.1.0").stage == "research_candidate"


def test_permission_rules_in_db_and_guard(db: psycopg.Connection[Any], env: DatasetStore) -> None:
    spec = _register(db, "SYN-065")
    for k, stage in enumerate(REPORT_STAGES):
        rep = _report(db, env, spec, stage)
        t = lifecycle.apply_report(
            db,
            rep.report_id,
            gate_policy=LENIENT,
            risk_policy=("valtest", 1),
            now=T0 + timedelta(minutes=k),
        )
    perm = t.permission
    assert perm is not None
    # live permission on a paper approval is refused by the DB trigger
    with pytest.raises(psycopg.errors.RaiseException, match="live requires"), db.transaction():
        db.execute(
            """INSERT INTO trading_permissions (permission_id, strategy_id, version, mode,
                       instrument_id, approval_id, risk_policy_id, risk_policy_version, granted_at,
                       expires_at, payload, created_by)
                   VALUES ('perm_sql', 'SYN-065', '1.0.0', 'live', 'binance:usdm_perp:BTCUSDT',
                           %s, 'valtest', 1, now(), NULL, '{}'::jsonb, 'x')""",
            (perm.approval_id,),
        )
    # the guard rejects a request for another version / instrument / mode with this permission
    approval = lifecycle.get_approval(db, perm.approval_id)
    policy = get_policy(db, "valtest", 1)
    assert policy is not None
    req = make_exec_request(
        strategy={"strategy_id": "SYN-065", "strategy_version": "9.9.9"},
        permission_id=perm.permission_id,
        mode="paper",
    )
    res = {
        c.check: c.passed
        for c in check_permission(
            req, perm, approval, policy, now=T0 + timedelta(days=1), live_trading_enabled=False
        )
    }
    assert not res["permission_strategy_match"]
    # a policy that does not allow the mode cannot be used to issue a permission
    create_policy(db, "paperonly", limits_doc(allowed_modes=["paper"]), HUMAN)
    with pytest.raises(lifecycle.LifecycleError, match="does not allow live"):
        lifecycle._check_policy(db, "SYN-065", "1.0.0", get_policy(db, "paperonly"), "live")  # type: ignore[arg-type]

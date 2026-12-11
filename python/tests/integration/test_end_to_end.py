"""Cross-engine end-to-end test: one deterministic flow through the real public APIs.

Engine 01 (recorded REAL Binance spot archives + spot REST) -> metrics, DataQualityReport,
MarketSnapshot; SYNTHETIC USD-M perp candles + funding written through Engine 01's
normalized-dataset path (``append_series`` + ``publish_reference`` + quality report) because the
recorded fixtures hold one day of perp bars and Engine 04 needs ~93 days of warm-up -> Engine 02
news + calendar from recorded REAL feeds, point-in-time event list, EventStudyRequest for the
2026-12-09 FOMC decision -> Engine 03 event study on the real spot bars around that release,
deterministic critique, pre-registered rule decision -> Engine 04 rules classification persisted
-> Engine 05 registration (``system:`` actor), exploration backtest, candidate -> Engine 06
validation under a clearly named TEST-ONLY lenient gate policy, lifecycle to ``paper_trading``,
paper permission -> Engine 07 paper replay -> TradeOutcomes / StrategyHealthReport -> Engine 06
paper-evidence assessment -> AI layer (FakeProvider) daily brief stored as a draft.

Safety invariants are asserted along the way (see the individual tests). No network is used.
Time-line of the synthetic series (hours after 2024-01-01): in-sample 100-1600, out-of-sample
1600-2490, validation + approval to ``paper_trading`` at 2500, paper replay 2501-3200.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import polars as pl
import psycopg
import pytest

from quantlab.ai.inputs import BriefInputs
from quantlab.ai.providers import FakeProvider, LLMRequest
from quantlab.ai.store import ReviewPermissionError, get_output, review_output
from quantlab.ai.workflows import AIRunner, dry_run_report_output, market_report
from quantlab.common import contract_store
from quantlab.common.config import Settings, load_settings
from quantlab.common.datasets import DatasetStore
from quantlab.common.db import connect
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import to_iso_z
from quantlab.contracts import from_payload
from quantlab.contracts.generated.common_schema import Actor
from quantlab.contracts.generated.data_quality_report_schema import DataQualityReport
from quantlab.contracts.generated.market_regime_schema import MarketRegime
from quantlab.contracts.generated.market_snapshot_schema import MarketSnapshot
from quantlab.contracts.generated.news_event_schema import NewsEvent
from quantlab.contracts.generated.strategy_approval_schema import StrategyApproval
from quantlab.contracts.generated.strategy_health_report_schema import StrategyHealthReport
from quantlab.contracts.generated.strategy_specification_schema import StrategySpecification
from quantlab.contracts.registry import ContractValidationError, validate_payload
from quantlab.execution import journal
from quantlab.execution.live import LiveTradingNotAuthorizedError, assert_live_authorized
from quantlab.execution.permissions import find_permission
from quantlab.execution.service import RunSummary, paper_run
from quantlab.market.candles import (
    CANDLE_SCHEMA,
    CANDLE_SCHEMA_VERSION,
    CANDLE_VALUE_COLUMNS,
    resample_candles,
)
from quantlab.market.collector import ingest_candles
from quantlab.market.derivatives import FUNDING_SCHEMA_VERSION, FUNDING_VALUES
from quantlab.market.features import register_features
from quantlab.market.instruments import PERP_BTCUSDT, SPOT_BTCUSDT
from quantlab.market.loader import load_candles, load_metrics
from quantlab.market.quality import assess_candles, persist_report
from quantlab.market.series import append_series, publish_reference
from quantlab.market.snapshot import publish_market_snapshot
from quantlab.news import service as news
from quantlab.regime.service import run_classification
from quantlab.regime.store import load_observations
from quantlab.research import repository as research_repo
from quantlab.research import service as research
from quantlab.research import specs
from quantlab.research.decision import RULE_ID
from quantlab.research.repository import Actor as ResearchActor
from quantlab.risk import RiskPolicy, create_policy, disengage, engage, read_kill_switch
from quantlab.strategy import registry
from quantlab.strategy.base import PositionView
from quantlab.strategy.candidates import create_candidate
from quantlab.strategy.data import StrategyData, load_strategy_data
from quantlab.strategy.runs import build_request, execute
from quantlab.strategy.signals import latest_signal
from quantlab.validation import lifecycle
from quantlab.validation.dataops import perturb_future
from quantlab.validation.paper import assess_paper_evidence, collect_paper_evidence
from quantlab.validation.policy import REPORT_STAGES, GatePolicy, GateSpec
from quantlab.validation.runner import make_request
from quantlab.validation.store import run_validation
from quantlab.validation.walkforward import WalkForwardConfig
from tests.execution.conftest import risk_limits
from tests.market.conftest import SpotRestServer, make_ctx
from tests.news._helpers import RETRIEVED_AT, StepClock, fixture_fetcher
from tests.strategy.conftest import make_spec
from tests.strategy.synthetic import START as SYNTH_START
from tests.strategy.synthetic import synthetic_candles
from tests.validation.synthetic import synthetic_funding

pytestmark = pytest.mark.integration

Conn = psycopg.Connection[Any]

# --- real fixtures (Engine 01 / 02): retrieval on 2026-12-11 (see the fixture READMEs)
MARKET_NOW = datetime(2026, 12, 11, 10, 21, 35, tzinfo=UTC)
D9 = datetime(2026, 12, 9, tzinfo=UTC)
D10 = datetime(2026, 12, 10, tzinfo=UTC)
FOMC_STATEMENT = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261209a.htm"
FOMC_RELEASE = datetime(2026, 12, 9, 19, tzinfo=UTC)

# --- SYNTHETIC perp series + timeline (hours after 2024-01-01)
N_BARS = 3600
SYNTH_SEED = 11


def hours(h: int) -> datetime:
    return SYNTH_START + timedelta(hours=h)


IS_W = (hours(100), hours(1600))
OOS_W = (hours(1600), hours(2490))
WF = WalkForwardConfig(500, 250, 250, 24)
T_VALIDATION = hours(2500)
PAPER_START = hours(2501)
PAPER_END = hours(3200)
SYNTH_NOW = hours(N_BARS)

STRATEGY_ID = "ETOE-001"
REGISTRANT = "system:e2e-bootstrap"
VALIDATOR = Actor(type="system", id="engine06.validation")
TEST_HUMAN = Actor(type="human", id="test-human-synthetic-e2e")
AI_ACTOR = Actor(type="ai", id="claude-e2e-test")
RESEARCHER = ResearchActor("human", "e2e-test-researcher")
TEST_ONLY_GATES = GatePolicy(
    policy_id="test_only_lenient_e2e_integration",
    version=1,
    gates=(
        GateSpec(
            "min_trades",
            "is.trade_count",
            ">=",
            0,
            "exploratory_backtest",
            "evidence",
            "TEST-ONLY lenient gate policy (synthetic data) to exercise the end-to-end workflow; "
            "NOT a real validation",
        ),
    ),
    sensitivity_factors=(0.5,),
    leakage_cuts=1,
)


@dataclass
class Flow:
    """Everything the flow produced (ids, contracts) for the invariant tests."""

    url: str
    store: DatasetStore
    data_dir: Path
    spec: StrategySpecification
    data: StrategyData
    policy: RiskPolicy
    quality_reports: list[DataQualityReport] = field(default_factory=list)
    snapshots: list[MarketSnapshot] = field(default_factory=list)
    news_events: list[NewsEvent] = field(default_factory=list)
    finding: Any = None
    regime_counts: dict[str, int] = field(default_factory=dict)
    report_ids: list[str] = field(default_factory=list)
    paper: RunSummary | None = None
    brief: Any = None

    def conn(self) -> Conn:
        return connect(self.url)

    def settings(self) -> Settings:
        return Settings(
            database_url=self.url,
            data_dir=self.data_dir,
            live_trading_enabled=False,
            environment="test",
            anthropic_model="none",
            log_level="INFO",
        )


# ------------------------------------------------------------------------------- Engine 01
def _engine01_real_spot(conn: Conn, data_dir: Path, f: Flow) -> None:
    """REAL recorded Binance spot archive day 2026-12-09 (1h + native 4h) + spot REST."""
    ctx = make_ctx(conn, data_dir, MARKET_NOW, spot=SpotRestServer())
    r1 = ingest_candles(ctx, SPOT_BTCUSDT, "1h", D9, D10)
    r4 = ingest_candles(ctx, SPOT_BTCUSDT, "4h", D9, D10)
    assert r1.status == r4.status == "succeeded"
    assert r1.rows_added == 24 and r1.missing_after == 0 and r4.rows_added == 6
    assert r4.details["resample_mismatches"] == 0  # native 4h == 4h resampled from real 1h
    assert register_features(conn)  # metric FeatureDefinitions registered
    for r in (r1, r4):
        q = contract_store.get(conn, DataQualityReport, r.quality_report_id)
        assert q is not None and q.missing_count == 0
        f.quality_reports.append(q)
    snap = publish_market_snapshot(conn, f.store, SPOT_BTCUSDT, "1h", now=MARKET_NOW)
    assert to_iso_z(snap.as_of) == "2026-12-10T00:00:00Z"
    metrics = load_metrics(conn, f.store, SPOT_BTCUSDT.instrument_id, "1h")
    assert metrics.height == 24 and "return_1" in metrics.columns
    f.snapshots.append(snap)


def _engine01_synthetic_perp(conn: Conn, f: Flow) -> None:
    """SYNTHETIC perp 1h/4h candles + funding through Engine 01's normalized-dataset path."""
    c1 = synthetic_candles(N_BARS, seed=SYNTH_SEED).cast(CANDLE_SCHEMA)
    c4 = (
        resample_candles(c1, "1h", "4h")
        .with_columns(
            pl.lit("synthetic").alias("source"),
            pl.lit("synthetic://e2e-test").alias("source_uri"),
            pl.col("close_time").alias("ingested_at"),
        )
        .select(CANDLE_SCHEMA.names())
        .cast(CANDLE_SCHEMA)
    )
    meta = {"synthetic": True, "note": "SYNTHETIC end-to-end test data, not market data"}
    for tf, frame in (("1h", c1), ("4h", c4)):
        w = append_series(
            conn,
            f.store,
            dataset_id=f"candles.binance.usdm_perp.BTCUSDT.{tf}",
            dataset_kind="candles",
            layer="normalized",
            incoming=frame,
            key="open_time",
            value_columns=CANDLE_VALUE_COLUMNS,
            schema_version=CANDLE_SCHEMA_VERSION,
            time_column="open_time",
            instrument=PERP_BTCUSDT,
            timeframe=tf,
            source_id=None,
            metadata=meta,
        )
        assert w.stored is not None and w.new_version
        q = assess_candles(
            frame,
            instrument=PERP_BTCUSDT,
            timeframe=tf,
            start=SYNTH_START,
            end=SYNTH_NOW,
            now=SYNTH_NOW,
            dataset=w.stored,
        )
        persist_report(conn, q, instrument=PERP_BTCUSDT)
        publish_reference(
            conn,
            w.stored,
            kind="candles",
            instrument=PERP_BTCUSDT,
            timeframe=tf,
            time_end_exclusive=SYNTH_NOW,
            quality_report_id=q.report_id,
        )
        assert q.missing_count == 0
        f.quality_reports.append(q)
    fw = append_series(
        conn,
        f.store,
        dataset_id="funding_rates.binance.usdm_perp.BTCUSDT",
        dataset_kind="funding_rates",
        layer="normalized",
        incoming=synthetic_funding(c1),
        key="funding_time",
        value_columns=FUNDING_VALUES,
        schema_version=FUNDING_SCHEMA_VERSION,
        time_column="funding_time",
        instrument=PERP_BTCUSDT,
        timeframe=None,
        source_id=None,
        metadata=meta,
    )
    assert fw.stored is not None
    # the public loader reads exactly what was written
    loaded = load_candles(conn, f.store, PERP_BTCUSDT.instrument_id, "1h")
    assert loaded.height == N_BARS and loaded["close"].equals(c1["close"])
    f.snapshots.append(publish_market_snapshot(conn, f.store, PERP_BTCUSDT, "1h", now=SYNTH_NOW))


# ------------------------------------------------------------------------------- Engine 02/03
def _engine02_news(conn: Conn, f: Flow) -> str:
    """REAL recorded feeds + official calendars; returns the EventStudyRequest id."""
    clock = StepClock(RETRIEVED_AT)
    news.calendar_sync(conn, fixture_fetcher(), clock=clock)
    res = news.collect(conn, fixture_fetcher(), clock=clock)
    assert res.new_article_ids
    clock.now += timedelta(minutes=5)
    news.calendar_sync(conn, fixture_fetcher(), clock=clock)  # learns the official release time
    # point in time: nothing was known before the first fetch; every article is <= as_of
    assert news.events_as_of(conn, RETRIEVED_AT - timedelta(seconds=1)) == []
    as_of = clock.now + timedelta(minutes=1)
    events = news.events_as_of(conn, as_of, limit=None)
    for e in events:
        assert all(a.discovered_at <= as_of for a in e.articles)
    fomc = next(
        e
        for e in events
        if any(a.canonical_url.unicode_string() == FOMC_STATEMENT for a in e.articles)
    )
    assert fomc.verification_status == "verified_primary" and fomc.scheduled
    f.news_events = [fomc]
    req = news.create_event_study_request(
        conn,
        event_id=fomc.event_id,
        instrument=news.instrument_ref(),
        timeframe="1h",
        pre_window_bars=2,
        post_window_bars=3,
        baseline="unconditional",
        as_of=as_of,
        now=as_of,
    )
    assert req.event_time == FOMC_RELEASE  # aligned on the official release time known at as_of
    return req.request_id


def _engine03_event_study(conn: Conn, f: Flow, request_id: str) -> None:
    """Event study of the FOMC release on the REAL spot bars, critique, rule decision."""
    now = MARKET_NOW
    q = specs.make_question(
        title="How did BTC spot react to the 2026-12-09 FOMC decision?",
        description="End-to-end test question on real recorded data (one event).",
        observation="Engine 02 recorded a verified FOMC rate decision on 2026-12-09.",
        tags=["fomc", "event_study", "e2e"],
        created_at=now,
    )
    research_repo.add_question(conn, q, RESEARCHER)
    h = specs.hypothesis_from_spec(
        {
            "question_id": q.question_id,
            "statement": "BTC spot abnormal log returns after the FOMC release differ from zero.",
            "null_hypothesis": "Mean abnormal returns after the release are zero.",
            "alternative_hypothesis": "Mean abnormal returns after the release are non-zero.",
            "variables": [
                {"name": "car", "definition": "cumulative abnormal log return", "feature_ref": None}
            ],
            "horizons": ["1h", "3h"],
            "expected_direction": "two_sided",
            "falsification_criteria": "No significant abnormal return after Holm correction.",
        },
        created_at=now,
    )
    research_repo.add_hypothesis(conn, h, RESEARCHER)
    d = specs.experiment_from_spec(
        conn,
        f.store,
        {
            "hypothesis_id": h.hypothesis_id,
            "method": "event_study",
            "instrument": news.instrument_ref(),
            "timeframe": "1h",
            "time_range": {"start": "2026-12-09T00:00:00Z", "end": "2026-12-10T00:00:00Z"},
            "datasets": ["candles.binance.spot.BTCUSDT.1h"],
            "feature_refs": [],
            "condition": f"event_requests: {request_id}",
            "baseline": "unconditional",
            "label_definition": "car_log_return; pre=2",
            "horizons_bars": [1, 3],
            "statistical_test": {
                "name": "event_t",
                "alpha": 0.05,
                "alternative": "two-sided",
                "multiple_testing_correction": "holm",
            },
            "overlap_handling": "none",
            "random_seed": 7,
        },
        created_at=now,
    )
    research_repo.register_experiment(conn, d, RESEARCHER)
    run = research.run_and_record(conn, f.store, d.experiment_id, clock=lambda: now)
    assert run.result.status == "completed", run.result.error
    assert run.result.sample_size == 1  # one real event: descriptive only
    row = conn.execute(
        "SELECT status, result_ref FROM event_studies WHERE request_id=%s", (request_id,)
    ).fetchone()
    assert row == {"status": "completed", "result_ref": run.result.result_id}
    crit = research.critique(conn, "result", run.result.result_id, clock=lambda: now)
    assert crit.critic == "deterministic"
    with pytest.raises(research_repo.ResearchStateError, match="AI cannot decide"):
        research.decide(conn, h.hypothesis_id, decider=ResearchActor("ai", "claude"))
    finding = research.decide(
        conn, h.hypothesis_id, decider=ResearchActor("system", RULE_ID), clock=lambda: now
    )
    # one event can never support a conclusion: the pre-registered rule says inconclusive
    assert finding.conclusion == "inconclusive" and finding.review_status == "draft"
    f.finding = finding


# ------------------------------------------------------------------------------- Engine 04-06
def _engine04_regimes(conn: Conn, f: Flow) -> None:
    run = run_classification(
        conn,
        f.store,
        PERP_BTCUSDT.instrument_id,
        "1h",
        "rules",
        hours(0),
        SYNTH_NOW,
        now=SYNTH_NOW,
    )
    f.regime_counts = dict(run.counts)
    assert run.counts["observations_new"] == N_BARS
    again = run_classification(
        conn,
        f.store,
        PERP_BTCUSDT.instrument_id,
        "1h",
        "rules",
        hours(0),
        SYNTH_NOW,
        now=SYNTH_NOW,
    )
    assert again.counts["observations_new"] == 0  # idempotent


def _engine05_strategy(conn: Conn, f: Flow) -> str:
    assert registry.register(conn, f.spec, REGISTRANT)
    row = conn.execute(
        "SELECT created_by FROM strategy_versions WHERE strategy_id=%s AND version=%s",
        (f.spec.strategy_id, f.spec.version),
    ).fetchone()
    assert row is not None and row["created_by"] == REGISTRANT  # never an ai: registrant
    is_data = load_strategy_data(conn, f.store, f.spec, end=IS_W[1])
    req = build_request(f.spec, is_data, IS_W[0], IS_W[1], notes="e2e in-sample exploration")
    run = execute(conn, f.store, req, data=is_data, purpose="exploration", actor=REGISTRANT)
    cand = create_candidate(
        conn, f.spec.strategy_id, f.spec.version, [run.run_id], actor=REGISTRANT
    )
    return str(cand.candidate_id)


def _engine06_promote(conn: Conn, f: Flow, candidate_id: str) -> None:
    refs = load_strategy_data(conn, f.store, f.spec, end=OOS_W[1]).dataset_refs
    perm = None
    for k, stage in enumerate(REPORT_STAGES):
        with conn.transaction():
            req = make_request(
                f.spec,
                refs,
                stage,
                IS_W,
                OOS_W,
                walk_forward=WF,
                candidate_id=candidate_id,
                now=T_VALIDATION,
            )
            out = run_validation(
                conn, f.store, req, policy=TEST_ONLY_GATES, actor=VALIDATOR, now=T_VALIDATION
            )
            assert out.report.decision == "pass", out.report.gates
            gp = out.report.gate_policy
            assert gp is not None and gp.policy_id.startswith("test_only_")
            f.report_ids.append(out.report.report_id)
            if stage == "paper_trading":
                # an AI may never approve, not even a passing report
                with pytest.raises(lifecycle.LifecycleError):
                    lifecycle.approve(
                        conn,
                        f.spec.strategy_id,
                        f.spec.version,
                        stage,
                        AI_ACTOR,
                        "AI tries to approve",
                        report_id=out.report.report_id,
                        gate_policy=TEST_ONLY_GATES,
                        now=T_VALIDATION,
                    )
            t = lifecycle.apply_report(
                conn,
                out.report.report_id,
                actor=VALIDATOR,
                gate_policy=TEST_ONLY_GATES,
                risk_policy=(f.policy.policy_id, f.policy.version)
                if stage == "paper_trading"
                else None,
                now=T_VALIDATION + timedelta(minutes=k),
            )
            assert t.approval.approver.type == "system" and t.approval.decision == "approved"
            perm = t.permission
    assert perm is not None and perm.mode == "paper"
    assert lifecycle.current_stage(conn, f.spec.strategy_id, f.spec.version).stage == (
        "paper_trading"
    )


# ------------------------------------------------------------------------------- the flow
@pytest.fixture(scope="module")
def flow(e2e_db_url: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Flow]:
    data_dir = tmp_path_factory.mktemp("e2e_data")
    store = DatasetStore(data_dir)
    spec = make_spec(strategy_id=STRATEGY_ID)  # BTC-001 rules, own id (SYNTHETIC data only)
    with connect(e2e_db_url) as conn:
        policy = create_policy(conn, "test_only_e2e_risk", risk_limits(), TEST_HUMAN, now=hours(0))
        conn.commit()
        f = Flow(e2e_db_url, store, data_dir, spec, None, policy)  # type: ignore[arg-type]
        _engine01_real_spot(conn, data_dir, f)
        _engine01_synthetic_perp(conn, f)
        conn.commit()
        request_id = _engine02_news(conn, f)
        conn.commit()
        _engine03_event_study(conn, f, request_id)
        conn.commit()
        _engine04_regimes(conn, f)
        conn.commit()
        candidate_id = _engine05_strategy(conn, f)
        conn.commit()
        _engine06_promote(conn, f, candidate_id)
        conn.commit()
        f.data = load_strategy_data(conn, store, spec)
    # Engine 07: paper replay (own autocommit connections) of the lifecycle-permitted version
    f.paper = paper_run(
        f.url,
        spec,
        f.data,
        PAPER_START,
        PAPER_END,
        settings=f.settings(),
        data_dir=data_dir,
        capital=Decimal(100_000),
        latency_ms=500,
        label="e2e",
    )
    # AI layer: daily brief over the produced contracts (FakeProvider = deterministic template)
    with connect(e2e_db_url) as conn:
        regime = contract_store.latest(conn, MarketRegime, 1)
        inputs = BriefInputs(
            day=date(2026, 12, 10),
            snapshots=f.snapshots,
            regimes=regime,
            news=f.news_events,
            quality_reports=f.quality_reports,
        )

        def responder(_: LLMRequest) -> dict[str, Any]:
            return dry_run_report_output(inputs)

        provider = FakeProvider(responder=responder, model="template-dry-run")
        f.brief = market_report(AIRunner(provider=provider, conn=conn), inputs)
        conn.commit()
    yield f


def test_market_news_research_flow(flow: Flow) -> None:
    """Engines 01-03 produced validated contracts on real fixtures."""
    with flow.conn() as conn:
        kinds = {
            r["contract_type"]: r["n"]
            for r in conn.execute(
                "SELECT contract_type, count(*) AS n FROM contract_records GROUP BY 1"
            ).fetchall()
        }
    for t in (
        "MarketDataReference",
        "DataQualityReport",
        "MarketSnapshot",
        "FeatureDefinition",
        "EconomicCalendarEvent",
        "SourceVerification",
        "EventStudyRequest",
        "ExperimentDefinition",
        "ExperimentResult",
        "ResearchCritique",
        "ResearchFinding",
    ):
        assert kinds.get(t, 0) > 0, t
    assert flow.finding.decided_by.type == "rule"


def test_regime_persisted_and_matches_strategy_labels(flow: Flow) -> None:
    with flow.conn() as conn:
        obs = load_observations(conn, PERP_BTCUSDT.instrument_id, "1h", "regime_rules")
        n_contracts = conn.execute(
            "SELECT count(*) AS n FROM contract_records WHERE contract_type='MarketRegime'"
        ).fetchone()["n"]
    assert obs.height == N_BARS and n_contracts == N_BARS
    assert flow.regime_counts["observations"] == N_BARS
    # Engine 05 computes the same Engine 04 labels in process (default rules model)
    stored = obs.select("close_time", "regime_label")
    assert flow.data.regime is not None
    joined = flow.data.regime.join(stored, on="close_time", suffix="_stored")
    assert joined.height == N_BARS
    assert (joined["regime_label"] == joined["regime_label_stored"]).all()
    assert (obs["regime_label"] != "unknown").sum() > 1000  # after the warm-up


def test_paper_run_outcomes_health_and_engine06_evidence(flow: Flow) -> None:
    s = flow.paper
    assert s is not None and s.session.status == "completed" and s.session.mode == "paper"
    sid, ver = flow.spec.strategy_id, flow.spec.version
    with flow.conn() as conn:
        outcomes = journal.session_outcomes(conn, s.session.session_id)
        orders = journal.session_orders(conn, s.session.session_id)
        since = lifecycle.paper_since(conn, sid, ver)
        ev = collect_paper_evidence(conn, sid, ver, since)
        assessments = conn.execute(
            "SELECT count(*) AS n FROM risk_assessments WHERE decision='approve'"
        ).fetchone()["n"]
    assert outcomes and all(o.mode == "paper" for o in outcomes)
    assert orders and not [o for o in orders if o.status == "rejected"]
    assert assessments >= len([o for o in orders if o.parent_order_id is None])
    for o in outcomes:  # attribution identity
        assert o.gross_pnl_quote == pytest.approx(
            o.net_pnl_quote + o.fees_quote + o.slippage_quote + o.funding_quote, abs=1e-6
        )
    hr = s.health
    assert hr is not None and isinstance(hr.report, StrategyHealthReport)
    assert hr.report.mode == "paper" and hr.report.deviations
    # expectation = the (TEST-ONLY) passing ValidationReport; the status is whatever the
    # deviations say (the synthetic paper window differs a lot from the synthetic OOS window)
    assert hr.expected_source["ref"].startswith("ValidationReport:")
    assert len(ev.trade_outcomes) == len(outcomes) and ev.health_reports
    a = assess_paper_evidence(ev)
    gates = {g.gate: g for g in a.gates}
    assert gates["records_match_version"].passed
    assert gates["latest_status_ok"].passed == (hr.report.status in ("healthy", "watch"))
    # honest: ~29 days of synthetic paper trading are not enough evidence
    assert not gates["duration_days"].passed and not a.passed
    with flow.conn() as conn:
        # without passing paper evidence even a human cannot approve human_approval
        with pytest.raises(lifecycle.LifecycleError):
            lifecycle.approve(
                conn,
                sid,
                ver,
                "human_approval",
                TEST_HUMAN,
                "TEST-ONLY attempt",
                gate_policy=TEST_ONLY_GATES,
                now=PAPER_END,
            )
        conn.rollback()


def test_ai_brief_is_a_draft_and_ai_cannot_review_or_approve(flow: Flow) -> None:
    b = flow.brief
    assert b is not None and b.passed, b.guardrails.to_dict()
    assert b.record.status == "draft" and "report.md" in b.artifacts
    with flow.conn() as conn:
        stored = get_output(conn, b.record.output_id)
        assert stored is not None and stored.status == "draft"
        with pytest.raises(ReviewPermissionError):
            review_output(conn, b.record.output_id, actor=AI_ACTOR, status="accepted")
        conn.rollback()
        # the AI cannot approve a strategy: lifecycle refuses, whatever the stage
        with pytest.raises(lifecycle.LifecycleError):
            lifecycle.approve(
                conn,
                flow.spec.strategy_id,
                flow.spec.version,
                "human_approval",
                AI_ACTOR,
                "AI approval attempt",
                now=PAPER_END,
            )
        conn.rollback()
    approval = {
        "schema_version": "1.0.0",
        "approval_id": "appr_e2e_ai",
        "strategy": {"strategy_id": STRATEGY_ID, "strategy_version": "1.0.0"},
        "stage_from": "paper_trading",
        "stage_to": "human_approval",
        "decision": "approved",
        "validation_report_id": None,
        "approver": {"type": "ai", "id": "claude"},
        "reason": "AI approval attempt",
        "decided_at": to_iso_z(PAPER_END),
        "provenance": provenance("e2e.test", "1.0.0"),
    }
    with pytest.raises(ContractValidationError):  # schema: AI approver can never approve
        from_payload(StrategyApproval, approval)
    # schema: controlled_live_eligible requires a human approver (system refused too)
    live = {
        **approval,
        "stage_from": "human_approval",
        "stage_to": "controlled_live_eligible",
        "approver": {"type": "system", "id": "engine06.validation"},
    }
    with pytest.raises(ContractValidationError):
        from_payload(StrategyApproval, live)
    from_payload(StrategyApproval, {**live, "approver": {"type": "human", "id": "alice"}})
    with flow.conn() as conn:  # lifecycle: no stage skipping, no system live approval
        with pytest.raises(lifecycle.LifecycleError):
            lifecycle.approve(
                conn,
                flow.spec.strategy_id,
                flow.spec.version,
                "controlled_live_eligible",
                VALIDATOR,
                "system live attempt",
                now=PAPER_END,
            )
        conn.rollback()


def test_live_execution_refused_with_default_settings(
    flow: Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("QUANTLAB_LIVE_TRADING_ENABLED", raising=False)
    default = load_settings()
    assert default.live_trading_enabled is False
    sid, ver = flow.spec.strategy_id, flow.spec.version
    with flow.conn() as conn:
        paper = find_permission(conn, sid, ver, "paper", flow.spec.instrument)
        live = find_permission(conn, sid, ver, "live", flow.spec.instrument)
    assert paper is not None and live is None
    for settings in (default, dataclasses.replace(default, live_trading_enabled=True)):
        for grant in (None, paper):  # a paper permission never authorizes live trading
            with pytest.raises(LiveTradingNotAuthorizedError):
                assert_live_authorized(
                    settings, grant, strategy_id=sid, strategy_version=ver, now=PAPER_END
                )


def test_kill_switch_engaged_means_no_new_exposure(flow: Flow) -> None:
    s = flow.paper
    assert s is not None
    with flow.conn() as conn:
        first_entry = min(
            o.created_at
            for o in journal.session_orders(conn, s.session.session_id)
            if o.purpose == "entry"
        )
        engage(conn, AI_ACTOR, "TEST-ONLY: any actor may engage the kill switch", PAPER_START)
        conn.commit()
        assert read_kill_switch(conn, flow.data_dir).engaged
    try:
        ks = paper_run(
            flow.url,
            flow.spec,
            flow.data,
            PAPER_START,
            first_entry + timedelta(hours=6),
            settings=flow.settings(),
            data_dir=flow.data_dir,
            capital=Decimal(100_000),
            latency_ms=500,
            label="e2e-kill-switch",
            report=False,
        )
        with flow.conn() as conn:
            orders = journal.session_orders(conn, ks.session.session_id)
        assert orders == []  # nothing new while engaged
        rejected = [c for c in ks.cycles if c.outcome == "rejected"]
        assert rejected and all("kill_switch" in c.reasons for c in rejected)
    finally:
        with flow.conn() as conn:
            with pytest.raises(PermissionError):  # only a human may disengage
                disengage(conn, AI_ACTOR, "AI tries to disengage", PAPER_END)
            conn.rollback()
            disengage(conn, TEST_HUMAN, "TEST-ONLY recovery", PAPER_END)
            conn.commit()
            assert not read_kill_switch(conn, flow.data_dir).engaged


def test_no_look_ahead_regime_labels_and_signals(flow: Flow) -> None:
    """Perturbing every bar after t never changes Engine 04 labels or Engine 05 signals <= t."""
    data = flow.data
    flat = PositionView()  # flat
    for k, cut_h in enumerate((2400, 2800, 3300)):
        cut = hours(cut_h)
        pert = perturb_future(data, cut, seed=100 + k, regime_from_engine04=True)
        assert not pert.candles["close"].equals(data.candles["close"])
        assert data.regime is not None and pert.regime is not None
        before = data.regime.filter(pl.col("close_time") <= cut)
        after = pert.regime.filter(pl.col("close_time") <= cut)
        assert before.equals(after)
        assert not data.regime.equals(pert.regime)  # the future did change
        for as_of in (cut - timedelta(hours=24), cut):
            a = latest_signal(flow.spec, data, flat, as_of)
            b = latest_signal(flow.spec, pert, flat, as_of)
            assert (a.signal_id, a.action, a.features) == (b.signal_id, b.action, b.features)


def test_every_published_payload_validates_and_stores_are_append_only(flow: Flow) -> None:
    with flow.conn() as conn:
        rows = conn.execute(
            "SELECT contract_type, record_key, payload FROM contract_records ORDER BY 1, 2"
        ).fetchall()
        assert len(rows) > N_BARS
        for r in rows:
            validate_payload(r["contract_type"], r["payload"])
        audits = conn.execute("SELECT count(*) AS n FROM audit_logs").fetchone()["n"]
        assert audits > 0
        for sql in (
            "UPDATE contract_records SET producer='tampered'",
            "DELETE FROM contract_records",
            "UPDATE audit_logs SET action='tampered'",
            "DELETE FROM audit_logs",
        ):
            with pytest.raises(psycopg.Error):
                conn.execute(sql)
            conn.rollback()
        # nobody ever approved as AI, and every approval of the flow is system-made
        approvers = conn.execute("SELECT DISTINCT approver_type FROM strategy_approvals").fetchall()
    assert {r["approver_type"] for r in approvers} == {"system"}

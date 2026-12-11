"""Pre-registered example studies on real BTCUSDT data (master plan §8 example questions).

The definitions below were written **before** looking at any result and must not be tuned
afterwards; a changed definition gets a new experiment id and joins the hypothesis' multiple-
testing family. :func:`run_study` registers (idempotently) the question, hypotheses and
experiments on the latest dataset versions, runs each experiment once (unless ``rerun``),
critiques every result and lets the deterministic rule decide - whatever the outcome.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from quantlab.common.datasets import DatasetStore
from quantlab.common.timeutils import Clock, system_clock
from quantlab.contracts.generated.research_finding_schema import ResearchFinding
from quantlab.research import report, service, specs
from quantlab.research import repository as repo
from quantlab.research.decision import RULE_ID
from quantlab.research.repository import SYSTEM, Actor, Conn

PERIOD = {"start": "2023-01-01T00:00:00Z", "end": "2026-12-01T00:00:00Z"}
SPOT = {
    "symbol": "BTCUSDT",
    "base_asset": "BTC",
    "quote_asset": "USDT",
    "venue": "binance",
    "market_type": "spot",
}
PERP = {**SPOT, "market_type": "usdm_perp"}
HAC = {
    "name": "hac_t",
    "alpha": 0.05,
    "alternative": "greater",
    "multiple_testing_correction": "holm",
}


@dataclass(frozen=True)
class StudySpec:
    name: str
    question: dict[str, Any]
    hypotheses: list[dict[str, Any]]  # each with an 'experiments' list and 'limitations'
    tags: list[str] = field(default_factory=list)


VOL_COMPRESSION = StudySpec(
    name="vol_compression",
    tags=["volatility", "btc", "example-study"],
    question={
        "title": "Does BTC 1h volatility compression precede volatility expansion over the "
        "next 24h?",
        "description": "Master plan §8 example question. Compression = 24-bar realized "
        "volatility in the bottom 20% of its trailing 720-bar (30-day) history "
        "(Engine 01 feature vol_compression_flag@1).",
        "observation": "Traders often describe quiet BTC markets as 'the calm before the storm': "
        "low realized volatility is said to be followed by a volatility expansion.",
    },
    hypotheses=[
        {
            "key": "relative",
            "statement": "After a 1h volatility-compression bar, realized volatility over the "
            "next 24 hours rises relative to the trailing 24-hour realized volatility by more "
            "than after non-compressed bars.",
            "null_hypothesis": "The mean log ratio of forward to trailing 24-bar realized "
            "volatility is not higher after compression bars than after non-compression bars.",
            "alternative_hypothesis": "The mean log ratio of forward to trailing realized "
            "volatility is higher after compression bars than after non-compression bars.",
            "variables": [
                {
                    "name": "compression",
                    "definition": "realized_vol_24 percentile within trailing 720 bars <= 0.2",
                    "feature_ref": "vol_compression_flag@1",
                },
                {
                    "name": "volatility change",
                    "definition": "ln(RV of returns t+1..t+h / RV of returns t-h+1..t)",
                    "feature_ref": None,
                },
            ],
            "horizons": ["12h", "24h"],
            "expected_direction": "positive",
            "falsification_criteria": "Rejected if the Holm-corrected HAC test at h=24 is not "
            "significant and the standardised effect CI excludes effects >= 0.1, or if the "
            "effect CI lies below zero; accepted only if h=24 is significant with Hedges g >= "
            "0.1 and the sign holds in >= 2/3 of calendar years.",
            "limitations": [
                "The relative label is mechanically affected by mean reversion of volatility: "
                "a bar selected for unusually low trailing volatility is expected to show a "
                "higher forward/trailing ratio even without any 'breakout' mechanism. The "
                "absolute-level hypothesis of this question addresses this.",
            ],
            "experiments": [
                {
                    "method": "conditional_forward_returns",
                    "instrument": SPOT,
                    "timeframe": "1h",
                    "time_range": PERIOD,
                    "datasets": ["candles.binance.spot.BTCUSDT.1h"],
                    "feature_refs": ["vol_compression_flag@1"],
                    "condition": "vol_compression_flag == 1",
                    "baseline": "complement",
                    "label_definition": "realized_vol_log_ratio",
                    "horizons_bars": [12, 24],
                    "statistical_test": HAC,
                    "overlap_handling": "newey_west",
                    "random_seed": 20261211,
                    "analysis": {
                        "split_by": ["year"],
                        "n_bootstrap": 1000,
                        "ci_level": 0.95,
                        "min_sample_size": 100,
                        "decision_rule": {
                            "primary_horizons": [24],
                            "min_effect_size": 0.1,
                            "min_sign_consistency": 0.66,
                        },
                    },
                }
            ],
        },
        {
            "key": "absolute",
            "statement": "After a 1h volatility-compression bar, the absolute realized "
            "volatility over the next 24 hours is higher than after non-compressed bars.",
            "null_hypothesis": "Mean forward 24-bar realized volatility after compression bars "
            "is not higher than after non-compression bars.",
            "alternative_hypothesis": "Mean forward 24-bar realized volatility after "
            "compression bars is higher than after non-compression bars.",
            "variables": [
                {
                    "name": "compression",
                    "definition": "realized_vol_24 percentile within trailing 720 bars <= 0.2",
                    "feature_ref": "vol_compression_flag@1",
                },
                {
                    "name": "forward volatility",
                    "definition": "annualised RV of log returns t+1..t+h",
                    "feature_ref": None,
                },
            ],
            "horizons": ["12h", "24h"],
            "expected_direction": "positive",
            "falsification_criteria": "Rejected if the standardised effect CI at h=24 lies "
            "below zero or excludes effects >= 0.1 while not significant; accepted only if "
            "h=24 is significant (Holm, HAC) with Hedges g >= 0.1 and a sign consistent in >= "
            "2/3 of calendar years.",
            "limitations": [
                "Volatility clusters, so compressed bars are expected to be followed by lower "
                "absolute volatility unless an expansion mechanism dominates.",
            ],
            "experiments": [
                {
                    "method": "conditional_forward_returns",
                    "instrument": SPOT,
                    "timeframe": "1h",
                    "time_range": PERIOD,
                    "datasets": ["candles.binance.spot.BTCUSDT.1h"],
                    "feature_refs": ["vol_compression_flag@1"],
                    "condition": "vol_compression_flag == 1",
                    "baseline": "complement",
                    "label_definition": "realized_vol",
                    "horizons_bars": [12, 24],
                    "statistical_test": HAC,
                    "overlap_handling": "newey_west",
                    "random_seed": 20261211,
                    "analysis": {
                        "split_by": ["year"],
                        "n_bootstrap": 1000,
                        "ci_level": 0.95,
                        "min_sample_size": 100,
                        "decision_rule": {
                            "primary_horizons": [24],
                            "min_effect_size": 0.1,
                            "min_sign_consistency": 0.66,
                        },
                    },
                }
            ],
        },
    ],
)

OI_TREND = StudySpec(
    name="oi_trend",
    tags=["open-interest", "trend", "derivatives", "btc", "example-study"],
    question={
        "title": "Does rising open interest during a bullish trend add information about BTC "
        "forward returns?",
        "description": "Master plan §8 example hypothesis: rising BTC open interest during a "
        "bullish trend is associated with stronger forward returns (1h, 4h, 12h, 24h).",
        "observation": "Rising open interest in an uptrend is commonly read as new money "
        "confirming the trend.",
    },
    hypotheses=[
        {
            "key": "oi_bull",
            "statement": "During a bullish 4h trend, 1h bars at which USD-M BTCUSDT open "
            "interest (in BTC) rose over the previous 24 hours are followed by higher forward "
            "perpetual log returns at 1, 4, 12 and 24 hours than bullish-trend bars at which "
            "open interest did not rise.",
            "null_hypothesis": "Within bullish-trend bars, mean forward log returns after "
            "rising open interest are not higher than after non-rising open interest.",
            "alternative_hypothesis": "Within bullish-trend bars, mean forward log returns "
            "after rising open interest are higher than after non-rising open interest.",
            "variables": [
                {
                    "name": "bullish trend",
                    "definition": "last closed 4h close above its 4h SMA(50) and 4h SMA(50) "
                    "slope over 10 bars > 0",
                    "feature_ref": "h4_dist_sma_50@1",
                },
                {
                    "name": "trend slope",
                    "definition": "4h sma_slope_50 > 0",
                    "feature_ref": "h4_sma_slope_50@1",
                },
                {
                    "name": "rising open interest",
                    "definition": "ln(OI_base_t / OI_base_(t-24h)) > 0 (as-of 5m observations)",
                    "feature_ref": "oi_base_change_24@1",
                },
                {
                    "name": "forward return",
                    "definition": "ln(close_(t+h) / close_t) of the BTCUSDT perpetual",
                    "feature_ref": None,
                },
            ],
            "horizons": ["1h", "4h", "12h", "24h"],
            "expected_direction": "positive",
            "falsification_criteria": "Accepted only if all four horizons are significant "
            "after Holm correction (HAC t, one-sided), Hedges g >= 0.05 and the sign holds in "
            ">= 2/3 of calendar years; rejected if any effect CI lies below zero or every CI "
            "excludes g >= 0.05 without significance; otherwise inconclusive.",
            "limitations": [
                "Open interest is measured in base units to avoid mechanically mixing in price "
                "changes; perpetual returns are used for consistency with the OI venue.",
                "Funding, liquidations and spot flows are uncontrolled confounders.",
            ],
            "experiments": [
                {
                    "method": "conditional_forward_returns",
                    "instrument": PERP,
                    "timeframe": "1h",
                    "time_range": PERIOD,
                    "datasets": [
                        "candles.binance.usdm_perp.BTCUSDT.1h",
                        "candles.binance.usdm_perp.BTCUSDT.4h",
                        "open_interest.binance.usdm_perp.BTCUSDT.5m",
                    ],
                    "feature_refs": [
                        "h4_dist_sma_50@1",
                        "h4_sma_slope_50@1",
                        "oi_base_change_24@1",
                    ],
                    "condition": "h4_dist_sma_50 > 0 and h4_sma_slope_50 > 0 "
                    "and oi_base_change_24 > 0",
                    "baseline": "where: h4_dist_sma_50 > 0 and h4_sma_slope_50 > 0 "
                    "and oi_base_change_24 <= 0",
                    "label_definition": "log_return",
                    "horizons_bars": [1, 4, 12, 24],
                    "statistical_test": HAC,
                    "overlap_handling": "newey_west",
                    "random_seed": 20261211,
                    "analysis": {
                        "split_by": ["year"],
                        "n_bootstrap": 1000,
                        "ci_level": 0.95,
                        "min_sample_size": 100,
                        "decision_rule": {
                            "primary_horizons": [1, 4, 12, 24],
                            "min_effect_size": 0.05,
                            "min_sign_consistency": 0.66,
                        },
                    },
                }
            ],
        }
    ],
)

STUDIES: dict[str, StudySpec] = {s.name: s for s in (VOL_COMPRESSION, OI_TREND)}


@dataclass
class StudyOutcome:
    question_id: str
    hypotheses: list[str] = field(default_factory=list)
    experiments: list[str] = field(default_factory=list)
    results: list[str] = field(default_factory=list)
    findings: list[ResearchFinding] = field(default_factory=list)
    reports: list[str] = field(default_factory=list)


def run_study(
    conn: Conn,
    store: DatasetStore,
    name: str,
    *,
    actor: Actor = SYSTEM,
    rerun: bool = False,
    decide: bool = True,
    clock: Clock = system_clock,
) -> StudyOutcome:
    spec = STUDIES[name]
    now = clock()
    q = specs.make_question(**spec.question, tags=spec.tags, priority="high", created_at=now)
    existing_q = repo.get_question(conn, q.question_id)
    if existing_q is None:
        repo.add_question(conn, q, actor)
    out = StudyOutcome(q.question_id)
    for hspec in spec.hypotheses:
        hyp = specs.hypothesis_from_spec(
            {k: v for k, v in hspec.items() if k not in ("key", "experiments", "limitations")}
            | {"question_id": q.question_id},
            created_at=now,
        )
        if repo.get_hypothesis(conn, hyp.hypothesis_id) is None:
            repo.add_hypothesis(conn, hyp, actor, tags=spec.tags)
        out.hypotheses.append(hyp.hypothesis_id)
        for espec in hspec["experiments"]:
            eid = f"exp_{name}_{hspec['key']}_v1"
            existing = repo.get_experiment(conn, eid)
            if existing is None:
                defn = specs.experiment_from_spec(
                    conn,
                    store,
                    {**espec, "hypothesis_id": hyp.hypothesis_id, "experiment_id": eid},
                    created_at=now,
                )
                repo.register_experiment(conn, defn, actor)
            out.experiments.append(eid)
            done = [r for r in repo.results_for(conn, eid) if r.status == "completed"]
            if rerun or not done:
                run = service.run_and_record(conn, store, eid, clock=clock, actor=actor)
                out.results.append(run.result.result_id)
                service.critique(conn, "result", run.result.result_id, clock=clock)
            else:
                out.results.append(done[-1].result_id)
            service.critique(conn, "experiment", eid, clock=clock)
            out.reports.append(
                repo.store_artifact(
                    conn,
                    owner_type="experiment",
                    owner_id=eid,
                    kind="report_markdown",
                    content=report.experiment_report(conn, eid),
                )
            )
        rec = repo.require_hypothesis(conn, hyp.hypothesis_id)
        if decide and rec.stage == "critiqued":
            finding = service.decide(
                conn,
                hyp.hypothesis_id,
                decider=Actor("system", RULE_ID),
                limitations=list(hspec.get("limitations", [])),
                clock=clock,
            )
            out.findings.append(finding)
            out.reports.append(
                repo.store_artifact(
                    conn,
                    owner_type="finding",
                    owner_id=finding.finding_id,
                    kind="report_markdown",
                    content=report.finding_report(conn, finding.finding_id),
                )
            )
    return out

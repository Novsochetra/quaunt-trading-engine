"""SYNTHETIC contract payloads for AI-layer tests.

Every value here is invented for testing and labelled synthetic (titles start with
"SYNTHETIC", URLs use example.org). None of it represents real market data or news.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from quantlab.ai.inputs import BriefInputs
from quantlab.common.provenance import provenance
from quantlab.contracts import from_payload
from quantlab.contracts.generated.data_quality_report_schema import DataQualityReport
from quantlab.contracts.generated.experiment_result_schema import ExperimentResult
from quantlab.contracts.generated.feature_definition_schema import FeatureDefinition
from quantlab.contracts.generated.hypothesis_schema import Hypothesis
from quantlab.contracts.generated.market_regime_schema import MarketRegime
from quantlab.contracts.generated.market_snapshot_schema import MarketSnapshot
from quantlab.contracts.generated.news_event_schema import NewsEvent
from quantlab.contracts.generated.risk_assessment_schema import RiskAssessment

INSTR = {
    "symbol": "BTCUSDT",
    "base_asset": "BTC",
    "quote_asset": "USDT",
    "venue": "binance",
    "market_type": "usdm_perp",
}
SYNTH_DAY = date(2031, 3, 4)


def prov(producer: str = "tests.ai.synthetic") -> dict[str, Any]:
    return provenance(producer, "1.0.0")


def synthetic_news_event(
    event_id: str = "ev_synth_1",
    *,
    verification_status: str = "unverified",
    title: str = "SYNTHETIC: central bank cuts policy rate by 25 bps",
    summary: str | None = "SYNTHETIC test event.",
    day: date = SYNTH_DAY,
) -> NewsEvent:
    ts = f"{day.isoformat()}T14:00:00Z"
    return from_payload(
        NewsEvent,
        {
            "schema_version": "1.0.0",
            "event_id": event_id,
            "canonical_title": title,
            "summary": summary,
            "category": "monetary_policy",
            "event_type": "rate_decision",
            "scheduled": True,
            "assets": ["BTC"],
            "entities": [{"name": "SYNTHETIC central bank", "type": "government"}],
            "geography": ["US"],
            "first_published_at": ts,
            "first_discovered_at": f"{day.isoformat()}T14:00:30Z",
            "articles": [
                {
                    "article_id": f"{event_id}_a1",
                    "url": f"https://example.org/synthetic/{event_id}",
                    "canonical_url": f"https://example.org/synthetic/{event_id}",
                    "source_name": "SYNTHETIC wire",
                    "source_type": "secondary_news",
                    "published_at": ts,
                    "discovered_at": f"{day.isoformat()}T14:00:30Z",
                    "headline": title,
                }
            ],
            "verification_status": verification_status,
            "primary_source_url": None,
            "provenance": prov(),
        },
    )


def synthetic_snapshot(
    snapshot_id: str = "snap_synth_1", *, quality: str = "ok", day: date = SYNTH_DAY
) -> MarketSnapshot:
    return from_payload(
        MarketSnapshot,
        {
            "schema_version": "1.0.0",
            "snapshot_id": snapshot_id,
            "instrument": INSTR,
            "timeframe": "1h",
            "as_of": f"{day.isoformat()}T10:00:00Z",
            "last_candle_open_time": f"{day.isoformat()}T09:00:00Z",
            "close_price": "43000.12",
            "metrics": [
                {
                    "name": "realized_vol_24h",
                    "value": 0.034567,
                    "unit": "ratio",
                    "status": "observed",
                    "feature_ref": "realized_vol_24h@1",
                    "observed_at": f"{day.isoformat()}T10:00:00Z",
                },
                {
                    "name": "funding_rate",
                    "value": None,
                    "unit": "ratio",
                    "status": "unavailable",
                    "feature_ref": "funding_rate@1",
                    "observed_at": f"{day.isoformat()}T10:00:00Z",
                },
            ],
            "data_quality_status": quality,
            "quality_report_id": None,
            "source_datasets": [],
            "provenance": prov(),
        },
    )


def synthetic_regime(regime_id: str = "rg_synth_1", *, day: date = SYNTH_DAY) -> MarketRegime:
    return from_payload(
        MarketRegime,
        {
            "schema_version": "1.0.0",
            "regime_id": regime_id,
            "instrument": INSTR,
            "timeframe": "1h",
            "feature_timestamp": f"{day.isoformat()}T10:00:00Z",
            "classified_at": f"{day.isoformat()}T10:00:05Z",
            "regime_label": "bullish_low_vol",
            "trend_state": "bullish",
            "volatility_state": "low",
            "momentum_state": "positive",
            "liquidity_state": "unavailable",
            "derivatives_positioning": {
                "funding_rate_zscore": None,
                "open_interest_change_pct": None,
                "status": "unavailable",
            },
            "confidence": None,
            "confidence_calibrated": False,
            "model": {"model_id": "rules", "model_version": "1.0.0", "model_type": "rule_based"},
            "features": [],
            "provenance": prov(),
        },
    )


def synthetic_dq_report(
    report_id: str = "dq_synth_1", *, status: str = "warn", day: date = SYNTH_DAY
) -> DataQualityReport:
    return from_payload(
        DataQualityReport,
        {
            "schema_version": "1.0.0",
            "report_id": report_id,
            "instrument": INSTR,
            "dataset_kind": "candles",
            "timeframe": "1h",
            "time_range": {
                "start": f"{day.isoformat()}T00:00:00Z",
                "end": f"{day.isoformat()}T10:00:00Z",
            },
            "checked_at": f"{day.isoformat()}T10:01:00Z",
            "status": status,
            "checks": [
                {
                    "check": "missing_intervals",
                    "status": status,
                    "severity": "warning",
                    "observed_count": 2,
                    "details": None,
                    "examples": [],
                }
            ],
            "gaps": [],
            "expected_rows": 10,
            "observed_rows": 8,
            "duplicate_count": 0,
            "missing_count": 2,
            "outlier_count": 0,
            "malformed_count": 0,
            "stale": False,
            "max_timestamp_drift_ms": None,
            "dataset": None,
            "provenance": prov(),
        },
    )


def synthetic_feature() -> FeatureDefinition:
    return from_payload(
        FeatureDefinition,
        {
            "schema_version": "1.0.0",
            "name": "realized_vol_24h",
            "version": 1,
            "description": "SYNTHETIC test feature: rolling realized volatility",
            "formula": "std(log returns over last 24 closed bars)",
            "inputs": ["close"],
            "unit": "ratio",
            "lookback_bars": 24,
            "uses_only_closed_bars": True,
            "code_ref": "tests.synthetic",
            "provenance": prov(),
        },
    )


def synthetic_hypothesis(hypothesis_id: str = "hyp_synth_1") -> Hypothesis:
    return from_payload(
        Hypothesis,
        {
            "schema_version": "1.0.0",
            "hypothesis_id": hypothesis_id,
            "question_id": "rq_synth_1",
            "statement": "SYNTHETIC: low volatility precedes higher volatility",
            "null_hypothesis": "Forward volatility does not differ after low-volatility bars",
            "alternative_hypothesis": "Forward volatility is higher after low-volatility bars",
            "variables": [
                {
                    "name": "rv",
                    "definition": "realized volatility",
                    "feature_ref": "realized_vol_24h@1",
                }
            ],
            "horizons": ["24h"],
            "expected_direction": "positive",
            "falsification_criteria": "Adjusted p-value above the threshold or effect below zero",
            "status": "testing",
            "origin": "human",
            "ai_output_id": None,
            "review_status": "accepted",
            "provenance": prov(),
        },
    )


def synthetic_experiment_result(result_id: str = "res_synth_1") -> ExperimentResult:
    return from_payload(
        ExperimentResult,
        {
            "schema_version": "1.0.0",
            "result_id": result_id,
            "experiment_id": "exp_synth_1",
            "run_id": "run_synth_1",
            "code_commit": None,
            "started_at": "2031-03-01T00:00:00Z",
            "finished_at": "2031-03-01T00:05:00Z",
            "status": "completed",
            "error": None,
            "sample_size": 812,
            "tests": [
                {
                    "name": "welch_t_24",
                    "horizon_bars": 24,
                    "statistic": 2.91,
                    "p_value": 0.0037,
                    "p_value_adjusted": 0.0148,
                    "effect_size": 0.21,
                    "effect_size_name": "cohens_d",
                    "ci_low": 0.07,
                    "ci_high": 0.35,
                    "ci_level": 0.95,
                    "n_treatment": 203,
                    "n_baseline": 609,
                    "treatment_mean": 0.012,
                    "baseline_mean": 0.009,
                    "significant_after_correction": True,
                }
            ],
            "warnings": [],
            "artifacts": [],
            "dataset_hashes": [],
            "provenance": prov(),
        },
    )


def synthetic_risk_assessment() -> RiskAssessment:
    return from_payload(
        RiskAssessment,
        {
            "schema_version": "1.0.0",
            "assessment_id": "ra_synth_1",
            "subject_type": "execution_request",
            "subject_id": "er_synth_1",
            "policy_id": "default",
            "policy_version": 3,
            "decision": "reject",
            "checks": [
                {
                    "check": "max_position_notional",
                    "passed": False,
                    "limit": 5000,
                    "observed": 7250.5,
                    "message": "position notional exceeds limit",
                },
                {
                    "check": "daily_loss_limit",
                    "passed": True,
                    "limit": 0.02,
                    "observed": 0.004,
                    "message": "ok",
                },
            ],
            "evaluated_at": "2031-03-04T10:00:00Z",
            "evaluator": "deterministic",
            "provenance": prov(),
        },
    )


def synthetic_brief_inputs(day: date = SYNTH_DAY) -> BriefInputs:
    return BriefInputs(
        day=day,
        snapshots=[synthetic_snapshot(day=day)],
        regimes=[synthetic_regime(day=day)],
        news=[synthetic_news_event(day=day)],
        quality_reports=[synthetic_dq_report(day=day)],
    )

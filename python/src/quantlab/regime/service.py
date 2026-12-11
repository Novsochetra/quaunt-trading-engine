"""Regime pipeline: load -> features -> classify -> store -> publish (per closed candle).

Labels are always computed on the full stored history up to ``end`` (as of ``end``) and then
windowed, so the label of a bar never depends on the requested window: warm-up, hysteresis
state and walk-forward refit anchors are the same in every run.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import polars as pl
import psycopg

from quantlab.common.datasets import DatasetStore
from quantlab.common.hashing import new_id
from quantlab.common.log import get_logger, log_event
from quantlab.common.timeutils import ensure_utc, system_clock
from quantlab.regime.classify import ClassificationResult, classify
from quantlab.regime.data import RegimeInputs, load_inputs
from quantlab.regime.features import (
    REGIME_FEATURES,
    FeatureConfig,
    build_features,
    register_regime_features,
)
from quantlab.regime.rules import RuleConfig
from quantlab.regime.statmodels import StatConfig
from quantlab.regime.store import (
    publish_contracts,
    record_run,
    register_model,
    store_observations,
    store_transitions,
)
from quantlab.regime.transitions import stability

log = get_logger(__name__)


@dataclass
class RunResult:
    run_id: str
    result: ClassificationResult
    window: pl.DataFrame  # rows with open_time in [start, end)
    inputs_unavailable: list[str]
    counts: dict[str, int] = field(default_factory=dict)


def compute(
    inputs: RegimeInputs,
    model: str = "rules",
    *,
    feature_config: FeatureConfig | None = None,
    rule_config: RuleConfig | None = None,
    stat_config: StatConfig | None = None,
) -> ClassificationResult:
    """Pure part of the pipeline: features + classification on loaded inputs."""
    fcfg = feature_config or FeatureConfig()
    feats = build_features(
        inputs.candles,
        inputs.timeframe,
        context=inputs.context,
        context_timeframe=inputs.context_timeframe,
        funding=inputs.funding,
        open_interest=inputs.open_interest,
        book_depth=inputs.book_depth,
        config=fcfg,
    )
    return classify(
        feats, model, rule_config=rule_config, stat_config=stat_config, feature_config=fcfg
    )


def run_classification(  # noqa: PLR0917
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    instrument_id: str,
    timeframe: str,
    model: str,
    start: datetime,
    end: datetime,
    *,
    persist: bool = True,
    publish: bool = True,
    now: datetime | None = None,
    inputs: RegimeInputs | None = None,
    feature_config: FeatureConfig | None = None,
    rule_config: RuleConfig | None = None,
    stat_config: StatConfig | None = None,
) -> RunResult:
    """Classify closed candles with ``open_time`` in ``[start, end)`` and (optionally) persist.

    Persisting writes ``regime_models``, ``feature_definitions``, ``regime_observations``,
    ``regime_transitions``, ``MarketRegime`` contracts and a ``regime_runs`` row, idempotently.
    The caller owns the transaction (commit on success).
    """
    start, end = ensure_utc(start), ensure_utc(end)
    started = ensure_utc(now or system_clock())
    run_id = new_id("rrun")
    inputs = inputs or load_inputs(conn, store, instrument_id, timeframe, end=end)
    result = compute(
        inputs,
        model,
        feature_config=feature_config,
        rule_config=rule_config,
        stat_config=stat_config,
    )
    window = result.frame.filter((pl.col("open_time") >= start) & (pl.col("open_time") < end))
    counts = {"observations": window.height}
    out = RunResult(run_id, result, window, inputs.unavailable, counts)
    if not persist:
        return out
    spec = result.model
    try:
        with conn.transaction():
            register_regime_features(conn)
            register_model(conn, spec, [f.ref for f in REGIME_FEATURES.values()])
            counts["observations_new"] = store_observations(
                conn,
                window,
                instrument_id=instrument_id,
                timeframe=timeframe,
                model=spec,
                run_id=run_id,
                classified_at=started,
            )
            # Transitions need the previous run of labels -> detect on full history, keep window.
            history = result.frame.filter(pl.col("open_time") < end)
            counts["transitions_new"] = store_transitions(
                conn,
                history,
                instrument_id=instrument_id,
                timeframe=timeframe,
                model=spec,
                run_id=run_id,
                start=start,
            )
            counts["contracts_new"] = (
                publish_contracts(
                    conn,
                    window,
                    instrument_id=instrument_id,
                    timeframe=timeframe,
                    model=spec,
                    sources=inputs.sources,
                    classified_at=started,
                )
                if publish
                else 0
            )
            summary: dict[str, Any] = {
                "stability": stability(window),
                "unavailable_inputs": inputs.unavailable,
            }
            if "refits" in result.diagnostics:
                summary["refits"] = len(result.diagnostics["refits"])
            record_run(
                conn,
                run_id=run_id,
                model=spec,
                instrument_id=instrument_id,
                timeframe=timeframe,
                context_timeframe=inputs.context_timeframe,
                start=start,
                end=end,
                status="succeeded",
                started_at=started,
                finished_at=system_clock(),
                counts=counts,
                sources=inputs.sources,
                summary=summary,
            )
    except Exception as exc:
        log_event(
            log,
            "regime run failed",
            logging.ERROR,
            run_id=run_id,
            model=spec.model_id,
            error=str(exc),
        )
        try:
            with conn.transaction():
                register_model(conn, spec, [f.ref for f in REGIME_FEATURES.values()])
                record_run(
                    conn,
                    run_id=run_id,
                    model=spec,
                    instrument_id=instrument_id,
                    timeframe=timeframe,
                    context_timeframe=inputs.context_timeframe,
                    start=start,
                    end=end,
                    status="failed",
                    started_at=started,
                    finished_at=system_clock(),
                    sources=inputs.sources,
                    error=str(exc)[:2000],
                )
        except Exception:  # pragma: no cover - best effort failure record
            log.exception("could not record failed regime run")
        raise
    log_event(log, "regime run", run_id=run_id, model=spec.model_id, **counts)
    return out

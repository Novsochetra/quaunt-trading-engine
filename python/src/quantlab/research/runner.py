"""Experiment runner: ``ExperimentDefinition`` + inputs -> ``ExperimentResult`` (+ metrics).

:func:`execute` is pure (same definition + same input frames -> identical tests and metrics,
bit-for-bit; randomness only through ``random_seed``). :func:`run_experiment` wraps it with
timing, code commit and dataset hashes and turns *any* exception into a ``status='failed'``
result carrying the error - failures are recorded, never dropped.
"""

from __future__ import annotations

import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from quantlab.common.hashing import new_id, sha256_json
from quantlab.common.provenance import code_commit, provenance
from quantlab.common.timeutils import Clock, ensure_utc, parse_utc, system_clock, to_iso_z
from quantlab.contracts import from_payload
from quantlab.contracts.generated.experiment_definition_schema import ExperimentDefinition
from quantlab.contracts.generated.experiment_result_schema import ExperimentResult
from quantlab.research import conditions
from quantlab.research.analysis import (
    AnalysisConfig,
    AnalysisConfigError,
    AnalysisOutput,
    MetricRow,
    analyze_conditional,
    analyze_regression,
)
from quantlab.research.event_study import EventStudyConfig, condition_onsets, run_event_study
from quantlab.research.frames import MarketInputs, build_analysis_frame, parse_label

PRODUCER = "engine03.research"
PRODUCER_VERSION = "1.0.0"
CODE_REF = "quantlab.research.runner:execute@1"
DEFAULT_N_BOOT = 2000
DEFAULT_CI = 0.95

EventResolver = Callable[[list[str]], list[tuple[str, datetime]]]


@dataclass
class RunOutput:
    result: ExperimentResult
    metrics: list[MetricRow] = field(default_factory=list)
    results_hash: str | None = None
    duration_ms: int = 0


def analysis_config(defn: ExperimentDefinition) -> AnalysisConfig:
    st = defn.statistical_test
    a = defn.analysis
    return AnalysisConfig(
        method=defn.method,
        test_name=st.name,
        alpha=st.alpha,
        alternative=st.alternative,
        correction=st.multiple_testing_correction,
        overlap=defn.overlap_handling,
        seed=defn.random_seed,
        n_boot=a.n_bootstrap if a else DEFAULT_N_BOOT,
        ci_level=a.ci_level if a else DEFAULT_CI,
        split_by=tuple(s.root for s in a.split_by) if a else ("year",),
        min_sample_size=a.min_sample_size if a else 30,
    )


def _event_times(
    defn: ExperimentDefinition,
    inputs: MarketInputs,
    resolver: EventResolver | None,
    min_gap: int,
) -> tuple[list[str], list[datetime]]:
    cond = defn.condition.strip()
    if cond.startswith("event_times:"):
        times = [parse_utc(t.strip()) for t in cond.split(":", 1)[1].split(",") if t.strip()]
        return [to_iso_z(t) for t in times], times
    if cond.startswith("event_requests:"):
        if resolver is None:
            raise AnalysisConfigError("event_requests need a database resolver")
        ids = [t.strip() for t in cond.split(":", 1)[1].split(",") if t.strip()]
        pairs = resolver(ids)
        return [p[0] for p in pairs], [p[1] for p in pairs]
    # condition-defined events: onset bars of the condition
    feats = [r.root for r in defn.feature_refs]
    af = build_analysis_frame(inputs, feats, "log_return", [1])
    frame = af.frame.with_columns(
        (conditions.to_expr(cond) & conditions.condition_valid(cond)).alias("_event")
    )
    times = condition_onsets(frame, "_event", min_gap)
    return [to_iso_z(t) for t in times], times


def execute(
    defn: ExperimentDefinition,
    inputs: MarketInputs,
    event_resolver: EventResolver | None = None,
) -> AnalysisOutput:
    """Run the analysis of ``defn`` on ``inputs`` (pure; raises on invalid definitions)."""
    start = ensure_utc(defn.time_range.start)
    end = ensure_utc(defn.time_range.end)
    horizons = sorted({h.root for h in defn.horizons_bars})
    feats = [r.root for r in defn.feature_refs]
    cfg = analysis_config(defn)
    if defn.method == "event_study":
        label = parse_label(defn.label_definition)
        if label.kind != "car_log_return":
            raise AnalysisConfigError("event_study label_definition must be 'car_log_return'")
        pre = int(label.params.get("pre", "24"))
        inp = inputs.truncated(end)
        ids, times = _event_times(defn, inp, event_resolver, pre + max(horizons) + 1)
        keep = [(i, t) for i, t in zip(ids, times, strict=True) if start <= t < end]
        out = run_event_study(
            inp.candles,
            defn.timeframe,
            [t for _, t in keep],
            EventStudyConfig(
                pre_bars=pre,
                horizons=tuple(horizons),
                baseline=defn.baseline.strip(),
                seed=defn.random_seed or 0,
                n_random=int(label.params.get("n_random", "50")),
                alpha=cfg.alpha,
                alternative=cfg.alternative,
                correction=cfg.correction,
                ci_level=cfg.ci_level,
            ),
            event_ids=[i for i, _ in keep],
        )
        return AnalysisOutput(out.tests, out.metrics, out.warnings, out.sample_size)
    af = build_analysis_frame(inputs, feats, defn.label_definition, horizons, start=start, end=end)
    if defn.method in ("conditional_forward_returns", "regime_conditional"):
        return analyze_conditional(af, defn.condition, defn.baseline, cfg)
    if defn.method in ("regression", "correlation"):
        return analyze_regression(af, defn.condition, cfg, correlation=defn.method == "correlation")
    raise AnalysisConfigError(f"method {defn.method!r} is not implemented by the runner")


def results_hash(tests: list[dict[str, Any]], metrics: list[MetricRow]) -> str:
    """Content hash of the numbers of a run (equal for reproduced runs)."""
    return sha256_json(
        {
            "tests": tests,
            "metrics": [[m.metric, m.horizon_bars, m.group, m.value] for m in metrics],
        }
    )


def run_experiment(
    defn: ExperimentDefinition,
    inputs: MarketInputs | Callable[[], MarketInputs],
    *,
    run_id: str | None = None,
    clock: Clock = system_clock,
    event_resolver: EventResolver | None = None,
) -> RunOutput:
    """Execute and wrap into an ``ExperimentResult`` (never raises for analysis errors)."""
    run_id = run_id or new_id("run")
    started = clock()
    t0 = time.perf_counter()
    status = "completed"
    error: str | None = None
    out = AnalysisOutput()
    try:
        data = inputs() if callable(inputs) else inputs
        out = execute(defn, data, event_resolver)
    except Exception as exc:  # recorded as a failed run, never dropped
        status = "failed"
        tb = traceback.extract_tb(exc.__traceback__)
        where = f" at {tb[-1].filename.rsplit('/', 1)[-1]}:{tb[-1].lineno}" if tb else ""
        error = f"{type(exc).__name__}: {exc}{where}"
        out = AnalysisOutput()
    duration_ms = int((time.perf_counter() - t0) * 1000)
    finished = clock()
    rhash = results_hash(out.tests, out.metrics) if status == "completed" else None
    sources = [
        {
            "kind": "dataset",
            "ref": f"{d.dataset_id}@{d.dataset_version}",
            "content_hash": d.content_hash,
            "retrieved_at": None,
        }
        for d in defn.datasets
    ]
    payload = {
        "schema_version": "1.0.0",
        "result_id": f"res_{run_id.removeprefix('run_')}",
        "experiment_id": defn.experiment_id,
        "run_id": run_id,
        "code_commit": code_commit(),
        "started_at": to_iso_z(started),
        "finished_at": to_iso_z(finished),
        "status": status,
        "error": error,
        "sample_size": out.sample_size,
        "tests": out.tests,
        "warnings": list(dict.fromkeys(out.warnings)),
        "artifacts": [
            {"kind": "contract", "ref": f"ExperimentDefinition:{defn.experiment_id}"},
            *sources,
        ],
        "dataset_hashes": [d.content_hash for d in defn.datasets],
        "provenance": provenance(
            PRODUCER,
            PRODUCER_VERSION,
            sources=sources,
            created_at=finished,
            notes=f"code_ref={defn.code_ref}; seed={defn.random_seed}; "
            f"duration_ms={duration_ms}; results_hash={rhash}",
        ),
    }
    result = from_payload(ExperimentResult, payload)
    return RunOutput(result, out.metrics, rhash, duration_ms)

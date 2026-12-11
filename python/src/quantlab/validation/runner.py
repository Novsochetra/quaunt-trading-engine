"""Validation orchestrator: ``ValidationRequest`` + spec + data -> ``ValidationReport`` (pure).

What runs depends on the target stage (gates are cumulative, see :mod:`.policy`):

=========================  ===============================================================
stage                      modules
=========================  ===============================================================
exploratory_backtest       IS backtest (data truncated at IS end), dataset/split/warm-up/
                           timing checks, cost methodology
methodology_review         + future-perturbation leakage test on the IS window, multiple-
                           testing aware IS evidence (Deflated Sharpe)
out_of_sample_validation   + OOS backtest, Sharpe CI, tail risk, cost stress (on OOS),
                           parameter sensitivity (on IS only), regime / period robustness
                           (IS+OOS), perturbation test over IS+OOS
walk_forward_validation    + walk-forward folds over IS+OOS (optional train-only selection)
paper_trading              + freshness of the validated data
=========================  ===============================================================

Before ``out_of_sample_validation`` the OOS data is not even loaded (callers pass data
truncated at the IS end, and this module truncates again). Every backtest is re-run here from
the registered spec and the pinned datasets; Engine 05's stored metrics are never used.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from quantlab.common.hashing import new_id
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import ensure_utc, interval_delta, system_clock, to_iso_z
from quantlab.contracts import from_payload, to_payload
from quantlab.contracts.generated.strategy_specification_schema import StrategySpecification
from quantlab.contracts.generated.validation_report_schema import ValidationReport
from quantlab.contracts.generated.validation_request_schema import ValidationRequest
from quantlab.sim import CostModel
from quantlab.strategy.backtest import BacktestResult, Engine, run_backtest
from quantlab.strategy.data import StrategyData
from quantlab.validation import leakage, methodology, robustness
from quantlab.validation.dataops import truncate_data
from quantlab.validation.measures import daily_returns, sharpe_ci, tail_risk
from quantlab.validation.policy import (
    DEFAULT_POLICY,
    GatePolicy,
    GateResult,
    decide,
    evaluate_gates,
    stage_index,
)
from quantlab.validation.walkforward import ParameterSelector, WalkForwardConfig, walk_forward

PRODUCER = "engine06.validation"
PRODUCER_VERSION = "1.0.0"
DEFAULT_SEED = 1729
PERF_KEYS = (
    "net_return",
    "gross_return",
    "cagr",
    "profit_factor",
    "max_drawdown",
    "sharpe",
    "sortino",
    "win_rate",
    "avg_win",
    "avg_loss",
    "expectancy",
    "exposure",
    "turnover",
    "fees_paid",
    "slippage_paid",
    "funding_paid",
    "trade_count",
    "bars",
)


@dataclass(frozen=True)
class ValidationInputs:
    request: ValidationRequest
    spec: StrategySpecification
    data: StrategyData
    n_trials: int | None = None
    trials_source: str = "undisclosed"
    trial_sharpes: Sequence[float] | None = None
    split_context: leakage.SplitContext = field(default_factory=leakage.SplitContext)
    verify_file: Callable[[Mapping[str, Any]], bool] | None = None
    selector: ParameterSelector | None = None
    now: datetime | None = None
    current_code_commit: str | None = None


@dataclass
class ValidationOutcome:
    report: ValidationReport
    metrics: dict[str, float | None]
    details: dict[str, Any]
    gates: list[GateResult]
    leakage_checks: list[GateResult]


def _num(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


NO_LOSS_PROFIT_FACTOR = 1000.0


def _prefixed(prefix: str, m: Mapping[str, Any]) -> dict[str, float | None]:
    """Flat gate metrics. A profit factor that is undefined only because there was no losing
    trade (``avg_loss`` null, wins present) is capped at :data:`NO_LOSS_PROFIT_FACTOR`."""
    out = {f"{prefix}.{k}": _num(m.get(k)) for k in PERF_KEYS}
    if out[f"{prefix}.profit_factor"] is None and m.get("avg_loss") is None and m.get("avg_win"):
        out[f"{prefix}.profit_factor"] = NO_LOSS_PROFIT_FACTOR
    return out


def _clean(obj: Any) -> Any:
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {str(k): _clean(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [_clean(v) for v in obj]
    return obj


def horizon_days(spec: StrategySpecification) -> int:
    """Label horizon in days (max holding period) - minimum bootstrap block length."""
    if not spec.max_holding_bars:
        return 1
    hours = interval_delta(spec.timeframe).total_seconds() / 3600 * spec.max_holding_bars
    return max(1, math.ceil(hours / 24))


def validate(
    inputs: ValidationInputs,
    *,
    policy: GatePolicy = DEFAULT_POLICY,
    engine: Engine = "event_driven",
    sweep_engine: Engine = "event_driven",
    regime_from_engine04: bool | None = None,
) -> ValidationOutcome:
    req, spec = inputs.request, inputs.spec
    stage = str(req.target_stage)
    k = stage_index(stage)
    if (req.strategy.strategy_id, req.strategy.strategy_version) != (
        spec.strategy_id,
        spec.version,
    ):
        raise ValueError("request and specification are for different strategy versions")
    seed = req.random_seed if req.random_seed is not None else DEFAULT_SEED
    now = ensure_utc(inputs.now) if inputs.now else system_clock()
    is_w = (ensure_utc(req.in_sample.start), ensure_utc(req.in_sample.end))
    oos_w = (ensure_utc(req.out_of_sample.start), ensure_utc(req.out_of_sample.end))
    use_oos = k >= stage_index("out_of_sample_validation")
    full = inputs.data if use_oos else truncate_data(inputs.data, is_w[1])
    is_data = truncate_data(full, is_w[1])
    regime04 = (
        regime_from_engine04 if regime_from_engine04 is not None else full.regime_model is not None
    )
    costs = CostModel.from_assumptions(spec.cost_assumptions)
    hz = horizon_days(spec)
    metrics: dict[str, float | None] = {}
    details: dict[str, Any] = {"seed": seed, "engine": engine, "sweep_engine": sweep_engine}

    # ---- in-sample (truncated data) --------------------------------------------------------
    is_res = run_backtest(spec, is_data, is_w[0], is_w[1], engine=engine, costs=costs)
    metrics |= _prefixed("is", is_res.metrics)
    for key, v in tail_risk(
        is_res.equity, is_res.initial_capital, seed=seed, horizon_days=hz
    ).items():
        metrics[f"is.{key}"] = v

    # ---- leakage checks ----------------------------------------------------------------------
    checks: list[GateResult] = [
        leakage.dataset_check(
            [d.model_dump(mode="json") for d in req.datasets], full.dataset_refs, inputs.verify_file
        ),
        *leakage.split_checks(is_w, oos_w, inputs.split_context),
    ]
    checks.append(leakage.warmup_check(spec, is_data, is_w[0]))
    timing = [leakage.execution_timing_check(is_res)]
    if k >= stage_index("methodology_review"):
        window, pdata = ((is_w[0], oos_w[1]), full) if use_oos else (is_w, is_data)
        checks += leakage.future_perturbation_check(
            spec,
            pdata,
            window[0],
            window[1],
            seed=seed,
            n_cuts=policy.leakage_cuts,
            engine=engine,
            regime_from_engine04=regime04,
        )
    checks.append(leakage.code_commit_check(spec.code_ref.code_commit, inputs.current_code_commit))

    # ---- methodology -------------------------------------------------------------------------
    violations = methodology.cost_violations(spec, costs, is_res)
    ev = methodology.engine_violation(is_res)
    if ev:
        violations.append(ev)
    metrics["methodology.cost_violations"] = float(len(violations))
    details["cost_violations"] = violations
    details["cost_model"] = costs.config()
    mt = methodology.multiple_testing(
        is_res, inputs.n_trials, inputs.trials_source, inputs.trial_sharpes
    )
    metrics |= mt.metrics("is")
    details["multiple_testing"] = methodology.describe(mt)

    # ---- out-of-sample, stress, sensitivity, regimes ----------------------------------------
    oos_res: BacktestResult | None = None
    stress_items: list[dict[str, Any]] = []
    sens_items: list[dict[str, Any]] = []
    regime_items: list[dict[str, Any]] = []
    if use_oos:
        oos_res = run_backtest(spec, full, oos_w[0], oos_w[1], engine=engine, costs=costs)
        timing.append(leakage.execution_timing_check(oos_res, "oos"))
        metrics |= _prefixed("oos", oos_res.metrics)
        dr = daily_returns(oos_res.equity, oos_res.initial_capital)
        lo, hi = sharpe_ci(dr, seed=seed, ci_level=policy.sharpe_ci_level, horizon=hz)
        metrics["oos.sharpe_ci_low"], metrics["oos.sharpe_ci_high"] = lo, hi
        for key, v in tail_risk(
            oos_res.equity, oos_res.initial_capital, seed=seed, horizon_days=hz
        ).items():
            metrics[f"oos.{key}"] = v
        is_sh, oos_sh = metrics.get("is.sharpe"), metrics.get("oos.sharpe")
        metrics["oos.is_sharpe_ratio"] = (
            oos_sh / is_sh if is_sh is not None and oos_sh is not None and is_sh > 0 else None
        )
        mults = sorted(
            {float(m.root) for m in req.cost_stress_multipliers}
            | {policy.stress_required_multiplier}
        )
        stress_items, extra = robustness.cost_stress(
            spec, full, oos_w[0], oos_w[1], costs, mults, engine=sweep_engine
        )
        metrics |= extra
        sens = robustness.parameter_sensitivity(
            spec,
            is_data,
            is_w[0],
            is_w[1],
            factors=policy.sensitivity_factors,
            engine=sweep_engine,
            costs=costs,
            chosen=is_res if sweep_engine == engine else None,
        )
        sens_items = sens.items
        metrics |= sens.metrics()
        whole = run_backtest(spec, full, is_w[0], oos_w[1], engine=engine, costs=costs)
        regime_items, rx = robustness.regime_metrics(whole)
        metrics |= rx
        metrics["period.return_ex_best_month"] = robustness.return_ex_best_month(whole)
        metrics |= _prefixed("full", whole.metrics)

    # ---- walk-forward ------------------------------------------------------------------------
    wf_items: list[dict[str, Any]] = []
    if k >= stage_index("walk_forward_validation"):
        if req.walk_forward is None:
            metrics["wf.folds"] = 0.0
            details["walk_forward"] = "no walk-forward configuration in the request"
        else:
            w = req.walk_forward
            cfg = WalkForwardConfig(
                w.train_bars, w.test_bars, w.step_bars, w.embargo_bars, bool(w.anchored)
            )
            wf = walk_forward(
                spec,
                full,
                is_w[0],
                oos_w[1],
                cfg,
                selector=inputs.selector,
                engine=engine,
                costs=costs,
            )
            wf_items = wf.report_items()
            metrics |= wf.metrics()
            details["walk_forward"] = {
                "config": cfg.__dict__,
                "selection": "train-only selector" if inputs.selector else "fixed spec parameters",
                "selected": [f.overrides for f in wf.folds],
            }
    if k >= stage_index("paper_trading"):
        metrics["freshness.days_since_oos_end"] = (now - oos_w[1]).total_seconds() / 86400

    # ---- gates -------------------------------------------------------------------------------
    checks.extend(timing)
    metrics["leakage.same_bar_executions"] = sum(float(t.value or 0.0) for t in timing)
    metrics["leakage.blocking_findings"] = float(leakage.blocking_count(checks))
    metrics["integrity.dataset_mismatches"] = _num(checks[0].value)
    gates = evaluate_gates(policy, stage, metrics)
    decision = decide(gates)
    details["is_diagnostics"] = _clean(is_res.diagnostics)
    if oos_res is not None:
        details["oos_diagnostics"] = _clean(oos_res.diagnostics)

    payload = {
        "schema_version": "1.0.0",
        "report_id": new_id("vr"),
        "request_id": req.request_id,
        "strategy": {"strategy_id": spec.strategy_id, "strategy_version": spec.version},
        "target_stage": stage,
        "decision": decision,
        "gates": [g.payload() for g in gates],
        "in_sample_metrics": _clean(is_res.metrics),
        "out_of_sample_metrics": None if oos_res is None else _clean(oos_res.metrics),
        "walk_forward_folds": _clean(wf_items),
        "regime_breakdown": _clean(regime_items),
        "cost_stress": _clean(stress_items),
        "parameter_sensitivity": _clean(sens_items),
        "leakage_checks": [c.payload() for c in checks],
        "validated_code_commit": spec.code_ref.code_commit,
        "random_seed": seed,
        "gate_policy": policy.ref(),
        "provenance": provenance(
            PRODUCER,
            PRODUCER_VERSION,
            [
                {
                    "kind": "dataset",
                    "ref": f"{r['dataset_id']}@v{r['dataset_version']}",
                    "content_hash": r["content_hash"],
                    "retrieved_at": None,
                }
                for r in full.dataset_refs
            ]
            + [
                {
                    "kind": "contract",
                    "ref": f"ValidationRequest:{req.request_id}",
                    "content_hash": None,
                    "retrieved_at": None,
                }
            ],
            created_at=now,
            notes=f"gate policy {policy.policy_id}@{policy.version}; decision {decision}",
        ),
    }
    report = from_payload(ValidationReport, payload)
    to_payload(report)
    return ValidationOutcome(report, metrics, _clean(details), gates, checks)


def make_request(
    spec: StrategySpecification,
    datasets: Sequence[Mapping[str, Any]],
    target_stage: str,
    in_sample: tuple[datetime, datetime],
    out_of_sample: tuple[datetime, datetime],
    *,
    walk_forward: WalkForwardConfig | None = None,
    cost_stress_multipliers: Sequence[float] = (1.5, 2.0, 3.0),
    requested_by: Mapping[str, str] | None = None,
    random_seed: int | None = DEFAULT_SEED,
    candidate_id: str | None = None,
    now: datetime | None = None,
) -> ValidationRequest:
    """Build (and schema-validate) a ``ValidationRequest`` for one exact strategy version."""
    payload = {
        "schema_version": "1.0.0",
        "request_id": new_id("vreq"),
        "strategy": {"strategy_id": spec.strategy_id, "strategy_version": spec.version},
        "target_stage": target_stage,
        "datasets": [dict(d) for d in datasets],
        "in_sample": {"start": to_iso_z(in_sample[0]), "end": to_iso_z(in_sample[1])},
        "out_of_sample": {"start": to_iso_z(out_of_sample[0]), "end": to_iso_z(out_of_sample[1])},
        "walk_forward": None
        if walk_forward is None
        else {
            "train_bars": walk_forward.train_bars,
            "test_bars": walk_forward.test_bars,
            "step_bars": walk_forward.step_bars,
            "embargo_bars": walk_forward.embargo_bars,
            "anchored": walk_forward.anchored,
        },
        "cost_stress_multipliers": [float(m) for m in cost_stress_multipliers],
        "requested_by": dict(requested_by or {"type": "system", "id": PRODUCER}),
        "random_seed": random_seed,
        "candidate_id": candidate_id,
        "provenance": provenance(PRODUCER, PRODUCER_VERSION, created_at=now),
    }
    return from_payload(ValidationRequest, payload)

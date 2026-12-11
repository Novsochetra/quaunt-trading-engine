"""Versioned gate policy: explicit acceptance criteria per promotion stage.

Gates are **cumulative**: the gate set of a stage is every gate introduced at that stage or an
earlier one, so a report for ``out_of_sample_validation`` re-checks the methodology gates too.
Several metrics are always required together - no stage is decided by one metric.

Each gate has a ``kind`` that drives the decision (:func:`decide`):

* ``integrity`` - leakage / methodology / reproducibility. Any failure => ``fail``.
* ``quality`` - performance and robustness. Failure with a measured value => ``fail``; an
  unmeasurable value (``None``, e.g. Sharpe of a flat equity curve) => ``needs_more_research``.
* ``evidence`` - sample size / coverage. Failure => ``needs_more_research``.

Thresholds and rationale live here (and in ``docs/engines/engine06_validation.md``). Changing
any threshold is a new policy **version**; reports record policy id, version and content hash.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from quantlab.common.hashing import sha256_json

Comparator = Literal[">", ">=", "<", "<=", "=="]
GateKind = Literal["integrity", "quality", "evidence"]
Decision = Literal["pass", "fail", "needs_more_research"]

# Promotion order (master plan §11). Validation reports exist for the stages up to paper_trading;
# human_approval needs paper-trading evidence, controlled_live_eligible a human decision.
PROMOTION_ORDER: tuple[str, ...] = (
    "research_candidate",
    "exploratory_backtest",
    "methodology_review",
    "out_of_sample_validation",
    "walk_forward_validation",
    "paper_trading",
    "human_approval",
    "controlled_live_eligible",
)
REPORT_STAGES: tuple[str, ...] = PROMOTION_ORDER[1:6]


def stage_index(stage: str) -> int:
    if stage not in PROMOTION_ORDER:
        raise ValueError(f"{stage!r} is not a promotion stage")
    return PROMOTION_ORDER.index(stage)


@dataclass(frozen=True)
class GateSpec:
    gate: str
    metric: str
    comparator: Comparator
    threshold: float
    stage: str  # first stage the gate applies to
    kind: GateKind
    rationale: str


@dataclass(frozen=True)
class GateResult:
    gate: str
    passed: bool
    metric: str | None
    value: float | None
    threshold: float | None
    comparator: Comparator | None
    details: str | None
    kind: GateKind = "integrity"
    blocking: bool = True  # leakage checks only: False = warning, not counted as a finding

    def payload(self) -> dict[str, Any]:
        """``ValidationReport`` gate / leakage-check item."""
        return {
            "gate": self.gate,
            "passed": self.passed,
            "metric": self.metric,
            "value": self.value,
            "threshold": self.threshold,
            "comparator": self.comparator,
            "details": self.details,
        }


def compare(value: float | None, comparator: Comparator, threshold: float) -> bool:
    if value is None or not math.isfinite(value):
        return False
    return {
        ">": value > threshold,
        ">=": value >= threshold,
        "<": value < threshold,
        "<=": value <= threshold,
        "==": value == threshold,
    }[comparator]


@dataclass(frozen=True)
class PaperPolicy:
    """Acceptance criteria for paper-trading evidence (paper_trading -> human_approval)."""

    min_days: float = 30.0
    min_trades: int = 20
    max_drawdown: float = 0.15
    max_abs_z: float = 3.0
    min_expectancy_t: float = -2.0
    ok_statuses: tuple[str, ...] = ("healthy", "watch")


@dataclass(frozen=True)
class GatePolicy:
    policy_id: str
    version: int
    gates: tuple[GateSpec, ...]
    paper: PaperPolicy = field(default_factory=PaperPolicy)
    # analysis settings that influence gate values (part of the versioned content)
    stress_required_multiplier: float = 2.0
    sensitivity_factors: tuple[float, ...] = (0.5, 0.75, 1.25, 1.5)
    sharpe_ci_level: float = 0.90
    leakage_cuts: int = 3
    min_history_warmup_factor: float = 1.0

    def for_stage(self, stage: str) -> list[GateSpec]:
        if stage not in REPORT_STAGES:
            raise ValueError(f"validation reports target one of {REPORT_STAGES}, not {stage!r}")
        k = stage_index(stage)
        return [g for g in self.gates if stage_index(g.stage) <= k]

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def content_hash(self) -> str:
        return sha256_json(self.to_json())

    def ref(self) -> dict[str, Any]:
        return {
            "policy_id": self.policy_id,
            "version": self.version,
            "content_hash": self.content_hash,
        }


def evaluate_gates(
    policy: GatePolicy, stage: str, metrics: Mapping[str, float | None]
) -> list[GateResult]:
    out: list[GateResult] = []
    for g in policy.for_stage(stage):
        value = metrics.get(g.metric)
        ok = compare(value, g.comparator, g.threshold)
        note = g.rationale if value is not None else f"not measurable ({g.metric} unavailable)"
        out.append(
            GateResult(
                g.gate, ok, g.metric, value, g.threshold, g.comparator, f"[{g.kind}] {note}", g.kind
            )
        )
    return out


def decide(gates: list[GateResult]) -> Decision:
    """pass / fail / needs_more_research from gate kinds (see module doc)."""
    failed = [g for g in gates if not g.passed]
    if not failed:
        return "pass"
    if any(g.kind == "integrity" for g in failed):
        return "fail"
    if any(g.kind == "quality" and g.value is not None for g in failed):
        return "fail"
    return "needs_more_research"


def _g(  # noqa: PLR0917
    gate: str,
    metric: str,
    comparator: Comparator,
    threshold: float,
    stage: str,
    kind: GateKind,
    why: str,
) -> GateSpec:
    return GateSpec(gate, metric, comparator, threshold, stage, kind, why)


EB, MR, OOS, WF, PT = REPORT_STAGES

DEFAULT_GATES: tuple[GateSpec, ...] = (
    # ---- exploratory_backtest: the backtest is reproducible and costed
    _g(
        "datasets_verified",
        "integrity.dataset_mismatches",
        "==",
        0,
        EB,
        "integrity",
        "every dataset re-read with its SHA-256 and identical to the request's pinned refs",
    ),
    _g(
        "costs_modelled",
        "methodology.cost_violations",
        "==",
        0,
        EB,
        "integrity",
        "fees and slippage > 0, funding included for perpetuals, costs actually charged",
    ),
    _g(
        "is_min_trades",
        "is.trade_count",
        ">=",
        30,
        EB,
        "evidence",
        "~30 round trips is the smallest sample where mean trade PnL has a usable standard error",
    ),
    # ---- methodology_review: no leakage, multiple-testing aware in-sample evidence
    _g(
        "no_blocking_leakage",
        "leakage.blocking_findings",
        "==",
        0,
        MR,
        "integrity",
        "future-perturbation, warm-up, timing, split and dataset checks all clean",
    ),
    _g(
        "next_bar_execution",
        "leakage.same_bar_executions",
        "==",
        0,
        MR,
        "integrity",
        "no fill earlier than the close of its signal bar",
    ),
    _g(
        "parameter_trials_disclosed",
        "methodology.trials_disclosed",
        "==",
        1,
        MR,
        "integrity",
        "number of parameter sets tried is known (StrategyCandidate / Engine 05 trial log)",
    ),
    _g(
        "is_net_sharpe_positive",
        "is.sharpe",
        ">",
        0,
        MR,
        "quality",
        "net-of-cost in-sample Sharpe must be positive",
    ),
    _g(
        "is_profit_factor",
        "is.profit_factor",
        ">=",
        1.1,
        MR,
        "quality",
        "gross wins must exceed gross losses by 10% after costs (thin edges vanish with costs)",
    ),
    _g(
        "is_deflated_sharpe",
        "is.deflated_sharpe",
        ">=",
        0.95,
        MR,
        "quality",
        "DSR (Bailey & Lopez de Prado 2014): P(true SR > expected max SR of N null trials) >= 95%",
    ),
    # ---- out_of_sample_validation: unseen data, costs, stability, regimes, tails
    _g(
        "oos_min_trades",
        "oos.trade_count",
        ">=",
        20,
        OOS,
        "evidence",
        "minimum OOS round trips for a meaningful OOS estimate",
    ),
    _g(
        "oos_net_sharpe_positive",
        "oos.sharpe",
        ">",
        0,
        OOS,
        "quality",
        "OOS net Sharpe must be positive",
    ),
    _g(
        "oos_sharpe_ci_lower",
        "oos.sharpe_ci_low",
        ">",
        0,
        OOS,
        "quality",
        "lower bound of the 90% block-bootstrap CI of OOS daily Sharpe must be > 0",
    ),
    _g(
        "oos_net_return_positive",
        "oos.net_return",
        ">",
        0,
        OOS,
        "quality",
        "OOS net return after all costs must be positive",
    ),
    _g(
        "oos_profit_factor",
        "oos.profit_factor",
        ">=",
        1.1,
        OOS,
        "quality",
        "OOS profit factor >= 1.1",
    ),
    _g(
        "oos_max_drawdown",
        "oos.max_drawdown",
        "<=",
        0.25,
        OOS,
        "quality",
        "OOS max drawdown <= 25% of equity (beyond the risk appetite of a first live allocation)",
    ),
    _g(
        "oos_is_sharpe_ratio",
        "oos.is_sharpe_ratio",
        ">=",
        0.3,
        OOS,
        "quality",
        "OOS Sharpe >= 30% of IS Sharpe; bigger decay indicates overfitting",
    ),
    _g(
        "cost_stress_2x_return",
        "stress.x2.net_return",
        ">",
        0,
        OOS,
        "quality",
        "still profitable OOS with fees, slippage and funding doubled",
    ),
    _g(
        "cost_stress_2x_sharpe",
        "stress.x2.sharpe",
        ">",
        0,
        OOS,
        "quality",
        "positive OOS Sharpe with doubled costs",
    ),
    _g(
        "param_neighbours_positive",
        "sensitivity.share_positive",
        ">=",
        0.6,
        OOS,
        "quality",
        "60% of one-at-a-time parameter neighbours (x0.5..x1.5) keep a positive IS Sharpe",
    ),
    _g(
        "param_neighbour_stability",
        "sensitivity.median_ratio",
        ">=",
        0.5,
        OOS,
        "quality",
        "median neighbour Sharpe >= 50% of the chosen Sharpe (a plateau, not a peak)",
    ),
    _g(
        "regime_concentration",
        "regime.max_pnl_share",
        "<=",
        0.8,
        OOS,
        "quality",
        "no single regime contributes more than 80% of total net trade PnL",
    ),
    _g(
        "period_concentration",
        "period.return_ex_best_month",
        ">",
        0,
        OOS,
        "quality",
        "net return stays positive when the best calendar month is removed",
    ),
    _g(
        "oos_expected_shortfall",
        "oos.cvar95_daily",
        ">=",
        -0.04,
        OOS,
        "quality",
        "mean of the worst 5% OOS days no worse than -4%",
    ),
    _g(
        "oos_bootstrap_drawdown",
        "oos.bootstrap_max_drawdown_p95",
        "<=",
        0.35,
        OOS,
        "quality",
        "95th percentile of block-bootstrapped OOS max drawdown <= 35%",
    ),
    # ---- walk_forward_validation: stable across rolling unseen windows
    _g("wf_min_folds", "wf.folds", ">=", 4, WF, "evidence", "at least 4 walk-forward test folds"),
    _g(
        "wf_min_trades",
        "wf.trade_count",
        ">=",
        30,
        WF,
        "evidence",
        "at least 30 round trips across all test folds",
    ),
    _g(
        "wf_positive_folds",
        "wf.positive_fold_share",
        ">=",
        0.6,
        WF,
        "quality",
        "net return positive in >= 60% of test folds",
    ),
    _g(
        "wf_aggregate_sharpe",
        "wf.aggregate_sharpe",
        ">",
        0,
        WF,
        "quality",
        "annualised Sharpe of concatenated test-fold daily returns > 0",
    ),
    _g(
        "wf_worst_fold_drawdown",
        "wf.worst_fold_max_drawdown",
        "<=",
        0.25,
        WF,
        "quality",
        "no test fold with a drawdown above 25%",
    ),
    # ---- paper_trading: the validated evidence is recent
    _g(
        "validation_data_recent",
        "freshness.days_since_oos_end",
        "<=",
        60,
        PT,
        "evidence",
        "OOS data ends within 60 days of the report (do not paper trade on stale validation)",
    ),
)

DEFAULT_POLICY = GatePolicy(policy_id="default", version=1, gates=DEFAULT_GATES)

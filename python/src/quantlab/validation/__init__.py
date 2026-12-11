"""Engine 06 - Validation: independent leakage, methodology, out-of-sample, walk-forward and
robustness validation, versioned gate policies and the strategy promotion lifecycle.

Imports market / regime / research / strategy / sim / risk (+ common, contracts); never ``ai``.
See ``docs/engines/engine06_validation.md``.

Public API:

* Validation: :func:`run_validation` (DB: re-run from registry + pinned datasets, persist,
  publish), :func:`validate` (pure), :class:`ValidationInputs`, :class:`ValidationOutcome`,
  :func:`make_request`, :func:`get_report`, :func:`report_metrics`, :func:`list_runs`.
* Policy: :class:`GatePolicy`, :class:`GateSpec`, :class:`GateResult`, :class:`PaperPolicy`,
  :data:`DEFAULT_POLICY`, :data:`PROMOTION_ORDER`, :func:`evaluate_gates`, :func:`decide`.
* Validators: :mod:`.leakage`, :mod:`.methodology`, :mod:`.robustness`, :mod:`.walkforward`
  (:class:`WalkForwardConfig`, :func:`grid_selector`), :mod:`.measures`.
* Lifecycle: :func:`approve`, :func:`apply_report`, :func:`pause`, :func:`resume`,
  :func:`reject`, :func:`retire`, :func:`return_for_research`, :func:`current_stage`,
  :func:`history`, :func:`get_approval`, :class:`LifecycleError`.
* Permissions (Engine 07): :func:`get_permission`, :func:`list_permissions`,
  :func:`revoke_permissions`, :func:`issue_permission`.
* Paper-trading evidence (Engine 07 -> 06): :class:`PaperTradingEvidence`,
  :func:`collect_paper_evidence`, :func:`assess_paper_evidence`.
"""

from quantlab.validation.lifecycle import (
    LifecycleError,
    StageState,
    Transition,
    apply_report,
    approve,
    current_stage,
    get_approval,
    get_permission,
    history,
    issue_permission,
    list_permissions,
    pause,
    reject,
    resume,
    retire,
    return_for_research,
    revoke_permissions,
)
from quantlab.validation.paper import (
    PaperAssessment,
    PaperTradingEvidence,
    assess_paper_evidence,
    collect_paper_evidence,
)
from quantlab.validation.policy import (
    DEFAULT_POLICY,
    PROMOTION_ORDER,
    GatePolicy,
    GateResult,
    GateSpec,
    PaperPolicy,
    decide,
    evaluate_gates,
)
from quantlab.validation.runner import ValidationInputs, ValidationOutcome, make_request, validate
from quantlab.validation.store import (
    ValidationRunError,
    get_report,
    list_runs,
    report_metrics,
    run_validation,
)
from quantlab.validation.walkforward import WalkForwardConfig, grid_selector

__all__ = [
    "DEFAULT_POLICY",
    "PROMOTION_ORDER",
    "GatePolicy",
    "GateResult",
    "GateSpec",
    "LifecycleError",
    "PaperAssessment",
    "PaperPolicy",
    "PaperTradingEvidence",
    "StageState",
    "Transition",
    "ValidationInputs",
    "ValidationOutcome",
    "ValidationRunError",
    "WalkForwardConfig",
    "apply_report",
    "approve",
    "assess_paper_evidence",
    "collect_paper_evidence",
    "current_stage",
    "decide",
    "evaluate_gates",
    "get_approval",
    "get_permission",
    "get_report",
    "grid_selector",
    "history",
    "issue_permission",
    "list_permissions",
    "list_runs",
    "make_request",
    "pause",
    "reject",
    "report_metrics",
    "resume",
    "retire",
    "return_for_research",
    "revoke_permissions",
    "run_validation",
    "validate",
]

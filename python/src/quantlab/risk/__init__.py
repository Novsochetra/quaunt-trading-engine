"""Engine 06 - Risk core: deterministic, non-bypassable risk policies and pre-trade checks.

Pure and deterministic; imports only ``quantlab.common`` and ``quantlab.contracts``; no AI.
See ``docs/engines/engine06_risk.md``.

Public API (Engine 07 consumes this):

* Policies: :class:`RiskPolicy`, :class:`RiskLimits`, :class:`InstrumentLimits`,
  :func:`create_policy`, :func:`get_policy`, :func:`policy_versions`.
* Guard: :class:`RiskContext`, :class:`MarketQuote`, :func:`evaluate` (pure),
  :func:`assess_and_record` (kill switch + evaluate + persist), :func:`check_permission`,
  :func:`project_exposure`, :func:`is_exposure_reducing`, :data:`CHECK_NAMES`.
* Kill switch: :func:`read_kill_switch`, :func:`kill_switch_status`, :func:`engage`,
  :func:`disengage`, :func:`engage_failsafe`, :func:`engage_file`.
* Monitors: :class:`EquityPoint`, :func:`compute_state`, :func:`circuit_breaker`,
  :func:`run_circuit_breaker`.
"""

from quantlab.risk.context import ContextValidationError, MarketQuote, RiskContext
from quantlab.risk.guard import (
    CHECK_NAMES,
    ExposureProjection,
    RiskInputError,
    check_permission,
    evaluate,
    failed_checks,
    is_exposure_reducing,
    project_exposure,
)
from quantlab.risk.killswitch import (
    KILL_SWITCH_FILENAME,
    KillSwitchError,
    KillSwitchState,
    disengage,
    engage,
    engage_failsafe,
    engage_file,
    kill_switch_status,
    read_kill_switch,
)
from quantlab.risk.monitors import (
    BreakerDecision,
    EquityPoint,
    RiskState,
    circuit_breaker,
    compute_state,
    drawdown_stage,
)
from quantlab.risk.policy import (
    InstrumentLimits,
    PolicyValidationError,
    RiskLimits,
    RiskPolicy,
    instrument_key,
)
from quantlab.risk.store import (
    ActorNotAllowedError,
    assess_and_record,
    create_policy,
    get_assessment,
    get_policy,
    policy_versions,
    record_assessment,
    run_circuit_breaker,
)

__all__ = [
    "CHECK_NAMES",
    "KILL_SWITCH_FILENAME",
    "ActorNotAllowedError",
    "BreakerDecision",
    "ContextValidationError",
    "EquityPoint",
    "ExposureProjection",
    "InstrumentLimits",
    "KillSwitchError",
    "KillSwitchState",
    "MarketQuote",
    "PolicyValidationError",
    "RiskContext",
    "RiskInputError",
    "RiskLimits",
    "RiskPolicy",
    "RiskState",
    "assess_and_record",
    "check_permission",
    "circuit_breaker",
    "compute_state",
    "create_policy",
    "disengage",
    "drawdown_stage",
    "engage",
    "engage_failsafe",
    "engage_file",
    "evaluate",
    "failed_checks",
    "get_assessment",
    "get_policy",
    "instrument_key",
    "is_exposure_reducing",
    "kill_switch_status",
    "policy_versions",
    "project_exposure",
    "read_kill_switch",
    "record_assessment",
    "run_circuit_breaker",
]

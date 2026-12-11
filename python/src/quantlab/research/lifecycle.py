"""Research lifecycle state machine (pure).

``Observation -> question -> hypothesis -> experiment -> evaluation -> critique ->
accepted / rejected / inconclusive -> knowledge base``.

The observation is stored on the question; a hypothesis carries the finer *stage*:

==================  ==========================================  ========================
stage               meaning                                     contract ``status``
==================  ==========================================  ========================
proposed            hypothesis registered                        proposed
experiment_defined  >= 1 immutable experiment registered        testing
evaluated           >= 1 run completed (failed runs retained)   testing
critiqued           deterministic critique stored                testing
accepted            finding decided (human / rule)               accepted
rejected            finding decided                              rejected
inconclusive        finding decided; may be re-opened            inconclusive
==================  ==========================================  ========================

Legal transitions are listed in :data:`HYPOTHESIS_TRANSITIONS`; anything else raises
:class:`IllegalTransitionError`. Registering a further experiment (a variant) after evaluation
moves the hypothesis back to ``experiment_defined``; every variant counts in the hypothesis'
multiple-testing family. ``accepted``/``rejected`` are terminal (re-testing needs a new
hypothesis, so the decided record is never rewritten).
"""

from __future__ import annotations

from typing import Literal

HypothesisStage = Literal[
    "proposed",
    "experiment_defined",
    "evaluated",
    "critiqued",
    "accepted",
    "rejected",
    "inconclusive",
]
QuestionStatus = Literal["open", "in_progress", "answered", "abandoned"]

HYPOTHESIS_TRANSITIONS: dict[str, frozenset[str]] = {
    "proposed": frozenset({"experiment_defined"}),
    "experiment_defined": frozenset({"evaluated"}),
    "evaluated": frozenset({"critiqued", "experiment_defined"}),
    "critiqued": frozenset({"accepted", "rejected", "inconclusive", "experiment_defined"}),
    "inconclusive": frozenset({"experiment_defined"}),
    "accepted": frozenset(),
    "rejected": frozenset(),
}
QUESTION_TRANSITIONS: dict[str, frozenset[str]] = {
    "open": frozenset({"in_progress", "abandoned"}),
    "in_progress": frozenset({"answered", "abandoned"}),
    "answered": frozenset({"in_progress"}),
    "abandoned": frozenset({"open"}),
}
FINAL_STAGES = frozenset({"accepted", "rejected", "inconclusive"})
STAGE_TO_STATUS: dict[str, str] = {
    "proposed": "proposed",
    "experiment_defined": "testing",
    "evaluated": "testing",
    "critiqued": "testing",
    "accepted": "accepted",
    "rejected": "rejected",
    "inconclusive": "inconclusive",
}


class IllegalTransitionError(ValueError):
    pass


def check_hypothesis_transition(current: str, target: str) -> None:
    allowed = HYPOTHESIS_TRANSITIONS.get(current)
    if allowed is None:
        raise IllegalTransitionError(f"unknown hypothesis stage {current!r}")
    if target not in allowed:
        raise IllegalTransitionError(
            f"hypothesis cannot move from {current!r} to {target!r} "
            f"(allowed: {sorted(allowed) or 'none - terminal'})"
        )


def check_question_transition(current: str, target: str) -> None:
    allowed = QUESTION_TRANSITIONS.get(current)
    if allowed is None:
        raise IllegalTransitionError(f"unknown question status {current!r}")
    if target not in allowed:
        raise IllegalTransitionError(
            f"question cannot move from {current!r} to {target!r} (allowed: {sorted(allowed)})"
        )


def stage_after_experiment_registered(current: str) -> str | None:
    """Stage after registering an experiment (``None`` = no change)."""
    if current == "experiment_defined":
        return None
    check_hypothesis_transition(current, "experiment_defined")
    return "experiment_defined"


def stage_after_run(current: str, completed: bool) -> str | None:
    """Stage after a run: completed runs move ``experiment_defined -> evaluated``; failed runs
    are recorded without a stage change."""
    if not completed or current != "experiment_defined":
        return None
    return "evaluated"

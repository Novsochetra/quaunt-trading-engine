"""Permission checks and live-mode gates (SYNTHETIC inputs)."""

from __future__ import annotations

import dataclasses
from datetime import timedelta
from typing import Any

import pytest

from quantlab.common.timeutils import to_iso_z
from quantlab.contracts import ContractValidationError
from quantlab.contracts.generated.common_schema import Actor
from quantlab.risk import check_permission
from tests.risk.factories import (
    NOW,
    check,
    failed,
    instrument,
    make_approval,
    make_context,
    make_permission,
    make_policy,
    make_position,
    make_request,
    run,
)

PERMISSION_CHECKS = {
    "permission_present",
    "permission_id_match",
    "permission_strategy_match",
    "permission_mode_match",
    "permission_instrument_match",
    "permission_not_revoked",
    "permission_validity_window",
    "permission_policy_match",
    "strategy_approval_valid",
    "live_requires_human_approval",
}


def test_missing_permission_fails_all_permission_checks() -> None:
    a = run(context=make_context(permission=None))
    assert a.decision == "reject"
    assert failed(a) >= PERMISSION_CHECKS


def _perm_fails(name: str, **perm: Any) -> None:
    a = run(context=make_context(permission=make_permission(**perm)))
    assert a.decision == "reject"
    assert name in failed(a), failed(a)


def test_permission_id_mismatch() -> None:
    _perm_fails("permission_id_match", permission_id="perm_other")


@pytest.mark.parametrize(
    "strategy",
    [
        {"strategy_id": "synthetic_trend", "strategy_version": "1.0.1"},
        {"strategy_id": "other", "strategy_version": "1.0.0"},
    ],
)
def test_exact_strategy_version_required(strategy: dict[str, str]) -> None:
    _perm_fails("permission_strategy_match", strategy=strategy)


def test_mode_mismatch() -> None:
    _perm_fails("permission_mode_match", mode="live")


def test_instrument_mismatch() -> None:
    _perm_fails("permission_instrument_match", instrument=instrument("ETHUSDT", "ETH"))


def test_revoked() -> None:
    _perm_fails(
        "permission_not_revoked",
        revoked=True,
        revoked_at=to_iso_z(NOW - timedelta(hours=1)),
        revoked_reason="synthetic",
    )


def test_expiry_is_exclusive() -> None:
    _perm_fails("permission_validity_window", expires_at=to_iso_z(NOW))
    ok = make_context(permission=make_permission(expires_at=to_iso_z(NOW + timedelta(seconds=1))))
    assert run(context=ok).decision == "approve"
    no_expiry = make_context(permission=make_permission(expires_at=None))
    assert run(context=no_expiry).decision == "approve"


def test_not_yet_granted() -> None:
    _perm_fails("permission_validity_window", granted_at=to_iso_z(NOW + timedelta(seconds=1)))
    at = make_context(permission=make_permission(granted_at=to_iso_z(NOW)))
    assert run(context=at).decision == "approve"


def test_policy_version_mismatch() -> None:
    a = run(policy=make_policy(version=2))
    assert failed(a) == {"permission_policy_match"}
    a = run(policy=make_policy(policy_id="other"))
    assert failed(a) == {"permission_policy_match"}


@pytest.mark.parametrize(
    "approval",
    [
        {"approval_id": "appr_other"},
        {"decision": "rejected"},
        {"decision": "paused"},
        {"stage_to": "walk_forward_validation"},
        {"strategy": {"strategy_id": "synthetic_trend", "strategy_version": "2.0.0"}},
        {"decided_at": to_iso_z(NOW + timedelta(seconds=1))},
    ],
)
def test_invalid_approval(approval: dict[str, Any]) -> None:
    a = run(context=make_context(approval=make_approval(**approval)))
    assert failed(a) == {"strategy_approval_valid"}


def test_missing_approval() -> None:
    assert failed(run(context=make_context(approval=None))) == {"strategy_approval_valid"}


def test_system_approval_allowed_for_paper() -> None:
    ctx = make_context(approval=make_approval(approver={"type": "system", "id": "validator"}))
    assert run(context=ctx).decision == "approve"


def test_ai_cannot_produce_an_approving_strategy_approval() -> None:
    with pytest.raises(ContractValidationError):
        make_approval(approver={"type": "ai", "id": "claude"})


def test_ai_rejected_approval_is_not_valid() -> None:
    ctx = make_context(
        approval=make_approval(approver={"type": "ai", "id": "claude"}, decision="rejected")
    )
    assert "strategy_approval_valid" in failed(run(context=ctx))


# ------------------------------------------------------------------ live mode


def live_context(**approval: Any) -> Any:
    appr = {"stage_from": "human_approval", "stage_to": "controlled_live_eligible", **approval}
    return make_context(permission=make_permission(mode="live"), approval=make_approval(**appr))


def test_live_rejected_by_default_even_with_human_live_permission() -> None:
    a = run(make_request(mode="live"), live_context(), live=False)
    assert a.decision == "reject"
    assert failed(a) == {"live_trading_enabled"}


def test_live_approved_only_with_flag_and_human_live_approval() -> None:
    a = run(make_request(mode="live"), live_context(), live=True)
    assert a.decision == "approve", failed(a)


def test_live_requires_human_approver() -> None:
    # the contract schema already forbids non-human approvals to controlled_live_eligible ...
    with pytest.raises(ContractValidationError):
        live_context(approver={"type": "system", "id": "x"})
    # ... and the guard re-checks independently (defence in depth, schema bypassed here)
    ctx = live_context()
    assert ctx.approval is not None
    forged = ctx.approval.model_copy(update={"approver": Actor(type="system", id="x")})
    a = run(make_request(mode="live"), dataclasses.replace(ctx, approval=forged), live=True)
    assert failed(a) == {"strategy_approval_valid", "live_requires_human_approval"}


def test_live_requires_live_eligible_stage() -> None:
    ctx = make_context(permission=make_permission(mode="live"), approval=make_approval())
    a = run(make_request(mode="live"), ctx, live=True)
    assert failed(a) == {"strategy_approval_valid", "live_requires_human_approval"}


def test_live_needs_policy_mode() -> None:
    a = run(
        make_request(mode="live"), live_context(), make_policy(allowed_modes=["paper"]), live=True
    )
    assert failed(a) == {"mode_allowed"}


def test_paper_permission_does_not_cover_live_request() -> None:
    a = run(make_request(mode="live"), make_context(), live=True)
    assert "permission_mode_match" in failed(a)


def test_live_flag_check_is_informational_in_paper() -> None:
    a = run(live=False)
    assert check(a, "live_trading_enabled").passed


def test_check_permission_standalone() -> None:
    checks = check_permission(
        make_request(),
        make_permission(),
        make_approval(),
        make_policy(),
        now=NOW,
        live_trading_enabled=False,
    )
    assert {c.check for c in checks} == PERMISSION_CHECKS | {"live_trading_enabled"}
    assert all(c.passed for c in checks)


# ---- wind-down after revocation / expiry -------------------------------------------------
REVOKED = {
    "revoked": True,
    "revoked_at": to_iso_z(NOW - timedelta(hours=1)),
    "revoked_reason": "synthetic pause",
}


def _closing_request() -> Any:
    return make_request(
        side="sell", reduce_only=True, quantity="0.05", order_type="market", limit_price=None
    )


@pytest.mark.parametrize(
    "perm_overrides",
    [REVOKED, {"expires_at": to_iso_z(NOW - timedelta(seconds=1))}],
    ids=["revoked", "expired"],
)
def test_revoked_or_expired_permission_allows_exposure_reducing_wind_down(
    perm_overrides: dict[str, Any],
) -> None:
    ctx = make_context(
        positions=(make_position("0.1"),), permission=make_permission(**perm_overrides)
    )
    closing = run(request=_closing_request(), context=ctx)
    assert closing.decision == "approve", failed(closing)
    # New exposure under the same permission is still rejected.
    opening = run(context=ctx)
    assert opening.decision == "reject"
    assert failed(opening) & {"permission_not_revoked", "permission_validity_window"}


def test_wind_down_still_requires_matching_version_and_mode() -> None:
    ctx = make_context(
        positions=(make_position("0.1"),),
        permission=make_permission(
            strategy={"strategy_id": "synthetic_trend", "strategy_version": "9.9.9"}, **REVOKED
        ),
    )
    a = run(request=_closing_request(), context=ctx)
    assert a.decision == "reject"
    assert "permission_strategy_match" in failed(a)


def test_revoked_permission_does_not_allow_flip() -> None:
    # selling more than the position would flip to short: not exposure-reducing
    ctx = make_context(positions=(make_position("0.1"),), permission=make_permission(**REVOKED))
    flip = make_request(
        side="sell", reduce_only=True, quantity="0.2", order_type="market", limit_price=None
    )
    assert run(request=flip, context=ctx).decision == "reject"

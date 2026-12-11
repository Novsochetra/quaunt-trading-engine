"""Strategy Permission Checker: find and check the ``TradingPermission`` for an exact strategy
version, mode and instrument (issued by Engine 06 validation).

Source of truth: Engine 06's lifecycle API - :func:`quantlab.validation.lifecycle.list_permissions`
(grant rows merged with the append-only ``trading_permission_revocations``; the immutable
``TradingPermission`` contract record alone does NOT show revocations) and
:func:`~quantlab.validation.lifecycle.get_approval`. Rule: among the permissions for the exact
strategy id + version + mode + instrument, the most recently *granted* one is authoritative.
Pause / reject / retire / return revoke every permission of the version; a resume issues a fresh
one. Missing, revoked, expired, not-yet-valid, wrong mode or wrong version => no order (fail
closed). The pre-trade risk guard re-checks all of this, and the database refuses an order whose
permission is missing, revoked or of another mode/strategy version.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg

from quantlab.common.timeutils import ensure_utc
from quantlab.contracts.generated.common_schema import InstrumentRef
from quantlab.contracts.generated.strategy_approval_schema import StrategyApproval
from quantlab.contracts.generated.trading_permission_schema import TradingPermission
from quantlab.validation.lifecycle import get_approval, list_permissions

PAPER_STAGES = frozenset({"paper_trading", "human_approval", "controlled_live_eligible"})
LIVE_STAGES = frozenset({"controlled_live_eligible"})


@dataclass(frozen=True)
class PermissionGrant:
    permission: TradingPermission
    approval: StrategyApproval | None


@dataclass(frozen=True)
class PermissionCheck:
    ok: bool
    reasons: tuple[str, ...]
    grant: PermissionGrant | None

    def to_json(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reasons": list(self.reasons),
            "permission_id": None if self.grant is None else self.grant.permission.permission_id,
        }


def find_permission(
    conn: psycopg.Connection[Any],
    strategy_id: str,
    strategy_version: str,
    mode: str,
    instrument: InstrumentRef,
) -> PermissionGrant | None:
    """Authoritative permission (with its current revocation state) for the exact strategy
    version / mode / instrument, or None."""
    perms = [
        p
        for p in list_permissions(conn, strategy_id, strategy_version)
        if p.mode == mode and p.instrument == instrument
    ]
    if not perms:
        return None
    perm = max(perms, key=lambda p: (p.granted_at, p.permission_id))
    return PermissionGrant(perm, get_approval(conn, perm.approval_id))


def check_grant(
    grant: PermissionGrant | None,
    *,
    strategy_id: str,
    strategy_version: str,
    mode: str,
    now: datetime,
    wind_down: bool = False,
) -> PermissionCheck:
    """Engine 07's own permission gate (the risk guard re-checks independently).

    ``wind_down=True`` (an exit of an existing position) tolerates a revoked or expired
    permission so a paused/retired strategy can always close exposure; all other conditions
    still apply. The risk guard independently confirms the order is exposure-reducing.
    """
    now = ensure_utc(now)
    if grant is None:
        return PermissionCheck(
            False, (f"no {mode} TradingPermission for {strategy_id}@{strategy_version}",), None
        )
    p, a = grant.permission, grant.approval
    reasons: list[str] = []
    if (p.strategy.strategy_id, p.strategy.strategy_version) != (strategy_id, strategy_version):
        reasons.append("permission is for another strategy version")
    if p.mode != mode:
        reasons.append(f"permission mode {p.mode} != {mode}")
    if (p.revoked or p.revoked_at is not None) and not wind_down:
        reasons.append(f"permission revoked: {p.revoked_reason}")
    if p.granted_at > now:
        reasons.append("permission not yet valid")
    if p.expires_at is not None and now >= p.expires_at and not wind_down:
        reasons.append("permission expired")
    if a is None:
        reasons.append("strategy approval record missing")
    else:
        stages = LIVE_STAGES if mode == "live" else PAPER_STAGES
        if a.decision != "approved" or a.stage_to not in stages:
            reasons.append(
                f"approval {a.approval_id} does not allow {mode} ({a.decision} -> {a.stage_to})"
            )
        if a.strategy != p.strategy:
            reasons.append("approval is for another strategy version")
        if mode == "live" and a.approver.type != "human":
            reasons.append("live requires a human approval")
    return PermissionCheck(not reasons, tuple(reasons), grant)

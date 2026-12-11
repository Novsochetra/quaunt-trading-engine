"""Drawdown / daily-loss monitors and the circuit-breaker decision (pure functions).

Inputs are account equity observations (quote asset, realized + unrealized, i.e. marked to
market). Only points with ``ts <= now`` are used (no look-ahead). Cash deposits/withdrawals are
not adjusted for: feed a flow-adjusted equity series if the account has external flows.

* Drawdown = ``(peak - equity) / peak`` with ``peak`` = running maximum of equity.
* Daily PnL = ``equity(now) - equity at 00:00 UTC``, where the start-of-day equity is the last
  observation at or before 00:00 UTC of ``now``'s day. If no such observation exists the value
  is unknown (``None``) and the guard fails closed.
* Stages: ``normal`` -> ``reduce_only`` (drawdown > reduce threshold) -> ``halt`` (drawdown >
  halt threshold). ``reduce_only`` is transient (recovers with equity); ``halt`` and a daily loss
  above ``max_daily_loss_quote`` are *hard* breaches: the circuit breaker engages the persistent
  kill switch, which only a human can disengage.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from itertools import pairwise
from typing import Literal

from quantlab.common.timeutils import ensure_utc
from quantlab.risk.policy import RiskLimits

Stage = Literal["normal", "reduce_only", "halt"]


@dataclass(frozen=True)
class EquityPoint:
    ts: datetime
    equity_quote: Decimal

    def __post_init__(self) -> None:
        object.__setattr__(self, "ts", ensure_utc(self.ts))
        if not self.equity_quote.is_finite():
            raise ValueError("equity must be finite")


@dataclass(frozen=True)
class RiskState:
    """Monitor output; fields map 1:1 onto ``RiskContext`` equity/PnL inputs."""

    as_of: datetime
    equity_quote: Decimal | None
    peak_equity_quote: Decimal | None
    drawdown_fraction: Decimal | None
    day_pnl_quote: Decimal | None
    day_pnl_utc_date: date
    stage: Stage | None
    daily_loss_breached: bool | None


@dataclass(frozen=True)
class BreakerDecision:
    trip: bool
    reasons: tuple[str, ...]
    state: RiskState


def _usable(points: Sequence[EquityPoint], now: datetime) -> list[EquityPoint]:
    now = ensure_utc(now)
    for a, b in pairwise(points):
        if b.ts < a.ts:
            raise ValueError("equity points must be sorted by time")
    return [p for p in points if p.ts <= now]


def drawdown_stage(drawdown: Decimal, limits: RiskLimits) -> Stage:
    if drawdown > limits.drawdown_halt_fraction:
        return "halt"
    if drawdown > limits.drawdown_reduce_only_fraction:
        return "reduce_only"
    return "normal"


def compute_state(points: Sequence[EquityPoint], now: datetime, limits: RiskLimits) -> RiskState:
    """Compute equity, peak, drawdown, day PnL and stage at ``now`` from an equity series."""
    now = ensure_utc(now)
    usable = _usable(points, now)
    day = now.date()
    if not usable:
        return RiskState(now, None, None, None, None, day, None, None)
    equity = usable[-1].equity_quote
    peak = max(p.equity_quote for p in usable)
    drawdown: Decimal | None = None
    stage: Stage | None = None
    if peak > 0 and equity > 0:
        drawdown = (peak - equity) / peak
        stage = drawdown_stage(drawdown, limits)
    else:
        stage = "halt"  # non-positive equity: worst case
    day_start = datetime.combine(day, time(0), tzinfo=UTC)
    before = [p for p in usable if p.ts <= day_start]
    day_pnl = None if not before else equity - before[-1].equity_quote
    breached = None if day_pnl is None else max(Decimal(0), -day_pnl) > limits.max_daily_loss_quote
    return RiskState(now, equity, peak, drawdown, day_pnl, day, stage, breached)


def circuit_breaker(
    points: Sequence[EquityPoint], now: datetime, limits: RiskLimits
) -> BreakerDecision:
    """Decide whether hard limits are breached (=> engage kill switch).

    Unknown state (no equity observations) does not trip the breaker by itself - the guard
    already rejects every order whose inputs are unknown - but is reported as a reason-free
    non-trip; callers should alert on it.
    """
    state = compute_state(points, now, limits)
    reasons: list[str] = []
    if state.stage == "halt":
        reasons.append(
            f"drawdown {state.drawdown_fraction} above halt threshold "
            f"{limits.drawdown_halt_fraction}"
            if state.drawdown_fraction is not None
            else "non-positive equity"
        )
    if state.daily_loss_breached:
        reasons.append(
            f"daily loss {-(state.day_pnl_quote or Decimal(0))} above "
            f"{limits.max_daily_loss_quote} {limits.quote_asset}"
        )
    return BreakerDecision(trip=bool(reasons), reasons=tuple(reasons), state=state)

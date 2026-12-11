"""Drawdown / daily-loss monitors and circuit-breaker decisions (SYNTHETIC equity series)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from quantlab.risk import EquityPoint, circuit_breaker, compute_state, drawdown_stage
from tests.risk.factories import NOW, make_policy

LIMITS = make_policy().limits
DAY_START = NOW.replace(hour=0)


def series(*values: tuple[float, str]) -> list[EquityPoint]:
    """(hours relative to NOW, equity) pairs."""
    return [EquityPoint(NOW + timedelta(hours=h), Decimal(v)) for h, v in values]


def test_state_drawdown_and_day_pnl() -> None:
    pts = series((-30, "10000"), (-13, "10500"), (-12, "10200"), (-1, "9900"), (0, "9800"))
    st = compute_state(pts, NOW, LIMITS)
    assert st.equity_quote == Decimal("9800")
    assert st.peak_equity_quote == Decimal("10500")
    assert st.drawdown_fraction == (Decimal("10500") - Decimal("9800")) / Decimal("10500")
    assert st.day_pnl_quote == Decimal("9800") - Decimal("10200")  # last point <= 00:00 UTC
    assert st.day_pnl_utc_date == NOW.date()
    assert st.stage == "normal"
    assert st.daily_loss_breached is False


def test_point_exactly_at_midnight_is_day_start() -> None:
    pts = [EquityPoint(DAY_START, Decimal("10000")), EquityPoint(NOW, Decimal("9400"))]
    st = compute_state(pts, NOW, LIMITS)
    assert st.day_pnl_quote == Decimal("-600")
    assert st.daily_loss_breached is True


def test_no_look_ahead() -> None:
    pts = series((-20, "10000"), (0, "9000"), (1, "20000"))
    st = compute_state(pts, NOW, LIMITS)
    assert st.equity_quote == Decimal("9000")
    assert st.peak_equity_quote == Decimal("10000")


def test_unknown_day_start_is_none() -> None:
    pts = series((-1, "10000"), (0, "9000"))
    st = compute_state(pts, NOW, LIMITS)
    assert st.day_pnl_quote is None
    assert st.daily_loss_breached is None


def test_empty_series_unknown() -> None:
    st = compute_state([], NOW, LIMITS)
    assert st.equity_quote is None and st.stage is None
    assert circuit_breaker([], NOW, LIMITS).trip is False


def test_unsorted_series_rejected() -> None:
    with pytest.raises(ValueError):
        compute_state(series((0, "1"), (-1, "1")), NOW, LIMITS)


@pytest.mark.parametrize(
    ("dd", "stage"),
    [
        ("0", "normal"),
        ("0.10", "normal"),
        ("0.1001", "reduce_only"),
        ("0.20", "reduce_only"),
        ("0.2001", "halt"),
    ],
)
def test_drawdown_stage_boundaries(dd: str, stage: str) -> None:
    assert drawdown_stage(Decimal(dd), LIMITS) == stage


def test_breaker_trips_on_halt_drawdown() -> None:
    pts = series((-30, "10000"), (0, "7999"))
    d = circuit_breaker(pts, NOW, LIMITS)
    assert d.trip and "halt" in d.reasons[0]


def test_breaker_does_not_trip_at_halt_threshold() -> None:
    pts = series((-30, "10000"), (-13, "8100"), (0, "8000"))
    d = circuit_breaker(pts, NOW, LIMITS)
    assert d.state.stage == "reduce_only"
    assert not d.trip


def test_breaker_trips_on_daily_loss() -> None:
    pts = series((-13, "10000"), (0, "9499.99"))
    d = circuit_breaker(pts, NOW, LIMITS)
    assert d.trip and "daily loss" in d.reasons[0]
    at_limit = circuit_breaker(series((-13, "10000"), (0, "9500")), NOW, LIMITS)
    assert not at_limit.trip


def test_non_positive_equity_halts() -> None:
    d = circuit_breaker(series((-30, "100"), (0, "0")), NOW, LIMITS)
    assert d.trip and d.state.stage == "halt"

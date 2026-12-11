"""Paper-trading evidence assessment (the Engine 07 -> 06 interface) on SYNTHETIC records."""

from __future__ import annotations

from datetime import timedelta

from quantlab.validation.paper import PaperTradingEvidence, assess_paper_evidence
from quantlab.validation.policy import PaperPolicy
from tests.validation.synthetic import health_report, hours, paper_trade

SID, VER = "SYN-040", "1.0.0"
SINCE = hours(0)


def _evidence(n_trades: int = 25, days: int = 35, **hr: object) -> PaperTradingEvidence:
    trades = [
        paper_trade(SID, VER, i, SINCE + timedelta(hours=10 * i + 1), 1.0 + (i % 3) - 1.2)
        for i in range(n_trades)
    ]
    reports = [
        health_report(
            SID,
            VER,
            w,
            SINCE + timedelta(days=7 * w),
            SINCE + timedelta(days=min(7 * (w + 1), days)),
            **hr,
        )  # type: ignore[arg-type]
        for w in range((days + 6) // 7)
    ]
    return PaperTradingEvidence(SID, VER, SINCE, trades, reports)


def test_sufficient_healthy_paper_evidence_passes() -> None:
    a = assess_paper_evidence(_evidence())
    assert a.passed, [(g.gate, g.value) for g in a.gates if not g.passed]
    assert a.period_end is not None and (a.period_end - SINCE).days >= 30
    assert len(a.evidence_refs["trade_outcomes"]) == 25


def test_too_short_or_too_few_trades_fails() -> None:
    short = assess_paper_evidence(_evidence(days=14))
    assert not short.passed and "duration_days" in {g.gate for g in short.gates if not g.passed}
    few = assess_paper_evidence(_evidence(n_trades=5))
    assert not few.passed and "trade_count" in {g.gate for g in few.gates if not g.passed}


def test_unhealthy_or_deviating_paper_trading_fails() -> None:
    halted = assess_paper_evidence(_evidence(status="halted", action="pause"))
    failed = {g.gate for g in halted.gates if not g.passed}
    assert {"latest_status_ok", "no_halt_or_pause_recommendation"} <= failed
    dd = assess_paper_evidence(_evidence(max_dd=0.3))
    assert "max_drawdown" in {g.gate for g in dd.gates if not g.passed}
    z = assess_paper_evidence(_evidence(z=4.5))
    assert "max_abs_deviation_z" in {g.gate for g in z.gates if not g.passed}


def test_foreign_and_pre_approval_records_do_not_count() -> None:
    ev = _evidence()
    other = paper_trade(SID, "1.0.1", 99, SINCE + timedelta(hours=5), 5.0)  # other version
    backtest = paper_trade(SID, VER, 98, SINCE + timedelta(hours=5), 5.0, mode="backtest")
    early = paper_trade(SID, VER, 97, SINCE - timedelta(days=1), 5.0)  # before paper approval
    a = assess_paper_evidence(
        PaperTradingEvidence(
            SID, VER, SINCE, [*ev.trade_outcomes, other, backtest, early], ev.health_reports
        )
    )
    assert not a.passed
    assert {"records_match_version"} == {g.gate for g in a.gates if not g.passed}
    assert early.outcome_id not in a.evidence_refs["trade_outcomes"]


def test_policy_thresholds_are_configurable() -> None:
    lenient = PaperPolicy(min_days=7, min_trades=3)
    assert assess_paper_evidence(_evidence(n_trades=5, days=10), lenient).passed

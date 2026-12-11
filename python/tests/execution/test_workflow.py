"""Integration (temp DB, SYNTHETIC data): the full paper workflow's safety properties.

Covers: no order without permission / with a failed risk assessment (code path + DB trigger),
revocation blocks, kill switch blocks new exposure but lets exits through (and recovery after
disengage), reconciliation mismatch halts (+ kill switch), idempotent submission, safe retry
after timeouts, crash recovery without duplicate orders, attribution identities, health reports
and Engine 06 paper-evidence compatibility.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest

from quantlab.common.datasets import DatasetStore
from quantlab.execution import journal
from quantlab.execution.journal import Session
from quantlab.execution.orders import OrderManager
from quantlab.execution.paper import PaperExchange
from quantlab.execution.service import RunSummary, paper_run, session_costs, session_instrument
from quantlab.execution.venue import OrderIntent, VenueAccount, VenueTimeoutError
from quantlab.risk import engage, read_kill_switch
from quantlab.sim import CostModel, InstrumentSpec
from quantlab.validation import lifecycle
from quantlab.validation.paper import assess_paper_evidence, collect_paper_evidence
from tests.execution.conftest import (
    PAPER_END,
    PAPER_START,
    TEST_HUMAN,
    ReferenceRun,
    World,
    hours,
    label,
    make_world,
)

pytestmark = pytest.mark.integration

SHORT_END = hours(3000)  # ~500 bars


def run(w: World, lbl: str, end: datetime = SHORT_END, **kw: Any) -> RunSummary:
    return paper_run(
        w.url,
        w.spec,
        w.data,
        PAPER_START,
        end,
        settings=w.settings(),
        data_dir=w.data_dir,
        capital=Decimal(100_000),
        latency_ms=500,
        label=lbl,
        **kw,
    )


def trades(w: World, session_id: str) -> list[tuple[Any, ...]]:
    with w.conn() as conn:
        return [
            (o.entry_time, o.exit_time, o.direction, o.quantity, o.entry_price, o.exit_price)
            for o in journal.session_outcomes(conn, session_id)
        ]


def ref_trades_until(ref: ReferenceRun, until: datetime) -> list[tuple[Any, ...]]:
    return [t for t in trades(ref.world, ref.summary.session.session_id) if t[1] <= until]


def originated_orders(w: World, session_id: str) -> list[journal.OrderRow]:
    with w.conn() as conn:
        return [o for o in journal.session_orders(conn, session_id) if o.parent_order_id is None]


def ledger_acceptances(w: World, account: str) -> dict[str, int]:
    with w.conn() as conn:
        rows = conn.execute(
            """SELECT client_order_id, count(*) AS n FROM paper_venue_ledger
               WHERE account_id=%s AND event_type='order_accepted' GROUP BY 1""",
            (account,),
        ).fetchall()
    return {r["client_order_id"]: int(r["n"]) for r in rows}


def venue_factory(cls: type[PaperExchange], w: World, **kw: Any) -> Any:
    def make(session: Session, inst: InstrumentSpec, costs: CostModel) -> PaperExchange:
        v = cls(w.url, session.venue_account_id, inst, costs, session.initial_capital)
        for k, val in kw.items():
            setattr(v, k, val)
        return v

    return make


# ------------------------------------------------------------------ permission / risk gating
def test_no_order_without_permission(fresh: World) -> None:
    s = run(fresh, label(), end=hours(2800))
    sid = s.session.session_id
    assert {c.outcome for c in s.cycles} <= {"hold", "blocked", "processed", "data_gap"}
    assert any(c.outcome == "blocked" for c in s.cycles)
    with fresh.conn() as conn:
        assert journal.session_orders(conn, sid) == []
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM execution_requests WHERE session_id=%s", (sid,)
            ).fetchone()["n"]
            == 0
        )
        blocked = journal.events(conn, sid, "blocked_permission")
    assert blocked and all(
        "no paper TradingPermission" in b["details"]["reasons"][0] for b in blocked
    )


def test_failed_risk_assessment_means_no_order(
    xdb_url: str, xstore: DatasetStore, tmp_path: Path
) -> None:
    # A TEST-ONLY policy that turns reduce-only at 0.01 % drawdown: after the first loss every
    # new entry fails the pre-trade guard (exits are exposure-reducing and still allowed).
    w = make_world(
        xdb_url, xstore, tmp_path / "d", promote=True, drawdown_reduce_only_fraction="0.0001"
    )
    s = run(w, label())
    sid = s.session.session_id
    rejected = [c for c in s.cycles if c.outcome == "rejected"]
    assert rejected and all("drawdown_reduce_only" in c.reasons for c in rejected)
    assert all(c.action in ("enter_long", "enter_short") for c in rejected)
    with w.conn() as conn:
        reqs = conn.execute(
            """SELECT q.decision, o.order_id FROM execution_requests q
               LEFT JOIN orders o ON o.request_id = q.request_id AND o.parent_order_id IS NULL
               WHERE q.session_id=%s""",
            (sid,),
        ).fetchall()
    assert {r["decision"] for r in reqs} == {"approve", "reject"}
    assert all((r["order_id"] is None) == (r["decision"] == "reject") for r in reqs)
    with w.conn() as conn:
        req = conn.execute(
            "SELECT * FROM execution_requests WHERE session_id=%s AND decision='reject' LIMIT 1",
            (sid,),
        ).fetchone()
        assert req["decision"] == "reject"
        ra = conn.execute(
            "SELECT decision FROM risk_assessments WHERE assessment_id=%s",
            (req["risk_assessment_id"],),
        ).fetchone()
        assert ra["decision"] == "reject"
        # the database refuses an order for a rejected request, whatever the code does
        with pytest.raises(psycopg.errors.RaiseException, match="not approved"), conn.transaction():
            journal.insert_order(
                conn,
                order_id="ord_forged",
                client_order_id="qlforged0000000000000000000000000",
                request_id=req["request_id"],
                session_id=sid,
                mode="paper",
                purpose="entry",
                side=req["side"],
                order_type="market",
                quantity=Decimal(req["quantity"]),
                reduce_only=False,
                at=hours(2700),
            )


def test_revoked_permission_blocks_new_orders(fresh_promoted: World) -> None:
    w, lbl = fresh_promoted, label()
    first = run(w, lbl, max_cycles=250)
    sid = first.session.session_id
    before = originated_orders(w, sid)
    assert before, "an order should have been placed while the permission was valid"
    with w.conn() as conn, conn.transaction():
        lifecycle.pause(conn, w.spec.strategy_id, w.spec.version, TEST_HUMAN, "TEST-ONLY revoke")
    rest = run(w, lbl)
    assert rest.session.status == "completed"
    after = originated_orders(w, sid)
    new = [o for o in after if o.order_id not in {b.order_id for b in before}]
    # No new exposure after revocation; exits (reduce-only wind-down) remain allowed.
    assert all(o.purpose == "exit" and o.reduce_only for o in new)
    with w.conn() as conn:
        blocked = journal.events(conn, sid, "blocked_permission")
        assert blocked and all(
            any("revoked" in r for r in b["details"]["reasons"]) for b in blocked
        )
        assert all(b["details"]["action"] in {"enter_long", "enter_short"} for b in blocked)
        # DB trigger: even a hand-made order for an approved request is refused once revoked
        req = conn.execute(
            """SELECT * FROM execution_requests WHERE session_id=%s AND decision='approve'
               ORDER BY created_at LIMIT 1""",
            (sid,),
        ).fetchone()
        with (
            pytest.raises(psycopg.errors.RaiseException, match="TradingPermission"),
            conn.transaction(),
        ):
            journal.insert_order(
                conn,
                order_id="ord_forged_after_revocation",
                client_order_id="qlforged1111111111111111111111111",
                request_id=req["request_id"],
                session_id=sid,
                mode="paper",
                purpose="take_profit" if req["purpose"] == "exit" else "exit",
                side=req["side"],
                order_type="market",
                quantity=Decimal(req["quantity"]),
                reduce_only=True,
                at=hours(2900),
            )


def test_revocation_with_open_position_still_allows_wind_down(fresh_promoted: World) -> None:
    """A paused strategy must always be able to close its exposure (reduce-only wind-down)."""
    w = fresh_promoted
    # Reference session without revocation: its first round trip.
    ref = run(w, label(), end=PAPER_END)
    ref_trades = trades(w, ref.session.session_id)
    assert ref_trades, "synthetic data should produce at least one round trip"
    first = ref_trades[0]
    entry_time = first[0]
    # Second session: revoke right after the first entry is filled.
    lbl = label()
    s = run(
        w, lbl, end=PAPER_END, max_cycles=int((entry_time - PAPER_START) / timedelta(hours=1)) + 1
    )
    sid = s.session.session_id
    with w.conn() as conn:
        assert journal.latest_position(conn, sid).quantity != "0"
    revoked_at = s.cycles[-1].bar_close_time
    with w.conn() as conn, conn.transaction():
        lifecycle.pause(conn, w.spec.strategy_id, w.spec.version, TEST_HUMAN, "TEST-ONLY revoke")
    run(w, lbl, end=PAPER_END)
    got = trades(w, sid)
    assert got[0] == first, "the open trade is closed exactly as without the revocation"
    assert len(got) == 1, "no new round trips after revocation"
    new = [o for o in originated_orders(w, sid) if o.created_at > revoked_at]
    assert all(o.purpose == "exit" and o.reduce_only for o in new)


# ------------------------------------------------------------------ emergency stop
def test_kill_switch_blocks_entries_allows_exits_then_recovers(
    reference_run: ReferenceRun,
) -> None:
    w = reference_run.world
    ref = trades(w, reference_run.summary.session.session_id)
    with w.conn() as conn:
        ref_out = journal.session_outcomes(conn, reference_run.summary.session.session_id)
    # a round trip closed by a strategy exit signal (an exposure-reducing ORDER), not the last
    k = next(i for i, o in enumerate(ref_out[:-2]) if o.exit_reason == "signal")
    entry, exit_ = ref_out[k].entry_time, ref_out[k].exit_time
    lbl = label()
    cycles_to_entry = int((entry - PAPER_START) / timedelta(hours=1)) + 1
    s1 = run(w, lbl, end=reference_run.end, max_cycles=cycles_to_entry)
    sid = s1.session.session_id
    with w.conn() as conn:
        assert journal.latest_position(conn, sid).quantity != "0"  # position is open
        with conn.transaction():
            engage(conn, TEST_HUMAN, "TEST-ONLY emergency stop", s1.cycles[-1].bar_close_time)
        assert read_kill_switch(conn, w.data_dir).engaged
    engaged_at = s1.cycles[-1].bar_close_time
    # run until the next reference entry after the exit (which must now be refused)
    nxt = ref_out[k + 1].entry_time
    s2 = run(
        w,
        lbl,
        end=reference_run.end,
        max_cycles=int((nxt - engaged_at) / timedelta(hours=1)) + 2,
    )
    got = trades(w, sid)
    assert got[k] == ref[k]  # the exit went through exactly as without the kill switch
    rejected = [c for c in s2.cycles if c.outcome == "rejected"]
    assert rejected and all("kill_switch" in c.reasons for c in rejected)
    assert all(c.action != "exit" for c in rejected)
    entries_while_engaged = [
        o for o in originated_orders(w, sid) if o.purpose == "entry" and o.created_at > engaged_at
    ]
    assert entries_while_engaged == []
    exits_while_engaged = [
        o for o in originated_orders(w, sid) if o.purpose == "exit" and o.created_at > engaged_at
    ]
    assert exits_while_engaged and all(o.status == "filled" for o in exits_while_engaged)
    assert exit_ <= s2.cycles[-1].bar_close_time
    # recovery: a human disengages; new entries are approved again
    from quantlab.risk import disengage  # noqa: PLC0415

    with w.conn() as conn, conn.transaction():
        disengage(conn, TEST_HUMAN, "TEST-ONLY recovery", s2.cycles[-1].bar_close_time)
    resumed_at = s2.cycles[-1].bar_close_time
    run(w, lbl, end=reference_run.end)
    assert any(
        o.purpose == "entry" and o.created_at > resumed_at for o in originated_orders(w, sid)
    )


# ------------------------------------------------------------------ reconciliation
class _TamperedVenue(PaperExchange):
    """The venue reports one extra BTC (e.g. a manual trade outside the system)."""

    def account(self) -> VenueAccount:
        a = super().account()
        pos = dict(a.positions)
        pos[self.spec.instrument_id] = pos.get(self.spec.instrument_id, Decimal(0)) + 1
        return VenueAccount(pos, a.cash_quote, a.open_client_order_ids)


def test_reconciliation_mismatch_halts_and_engages_kill_switch(promoted: World) -> None:
    w, lbl = promoted, label()
    s1 = run(w, lbl, max_cycles=100)
    sid = s1.session.session_id
    n_orders = len(originated_orders(w, sid))
    s2 = run(w, lbl, venue_factory=venue_factory(_TamperedVenue, w))
    assert s2.cycles[0].outcome == "halted"
    assert all(c.outcome == "halted" for c in s2.cycles)
    assert s2.session.status == "halted" and "reconciliation" in (s2.session.halt_reason or "")
    assert len(originated_orders(w, sid)) == n_orders  # no new orders while halted
    with w.conn() as conn:
        snap = journal.latest_position(conn, sid)
        assert snap is not None and snap.reconciled is False
        assert snap.reconciliation_diff
        assert journal.events(conn, sid, "reconciliation_mismatch")
        audit = conn.execute(
            "SELECT 1 FROM audit_logs WHERE subject_id=%s AND action LIKE %s",
            (sid, "%halt%"),
        ).fetchone()
        assert audit is not None
        # |1 BTC| x mark >> 1000 quote: the global kill switch was engaged via the risk API
        ks = read_kill_switch(conn, w.data_dir)
        assert ks.engaged and "reconciliation" in (ks.reason or "")


# ------------------------------------------------------------------ idempotency / retries
def test_double_submission_is_idempotent(reference_run: ReferenceRun) -> None:
    w, s = reference_run.world, reference_run.summary.session
    with w.conn() as conn:
        order = next(o for o in journal.session_orders(conn, s.session_id) if o.purpose == "entry")
        n_orders = len(journal.session_orders(conn, s.session_id))
        venue = PaperExchange(
            w.url, s.venue_account_id, session_instrument(s), session_costs(s), s.initial_capital
        )
        try:
            intent = OrderIntent(
                client_order_id=order.client_order_id,
                instrument_id=s.instrument_id,
                side=order.side,  # type: ignore[arg-type]
                quantity=order.quantity,
                order_type="market",
                reduce_only=False,
                purpose="entry",
                submitted_at=order.created_at,
            )
            before = ledger_acceptances(w, s.venue_account_id)
            again = OrderManager(conn, venue, s).place(order.request_id, intent, order.created_at)
            twice = venue.submit(intent)
            assert again.order_id == order.order_id and again.status == order.status
            assert twice.client_order_id == order.client_order_id
            assert ledger_acceptances(w, s.venue_account_id) == before
            _, created = journal.insert_order(
                conn,
                order_id=order.order_id,
                client_order_id=order.client_order_id,
                request_id=order.request_id,
                session_id=s.session_id,
                mode="paper",
                purpose="entry",
                side=order.side,
                order_type="market",
                quantity=order.quantity,
                reduce_only=False,
                at=order.created_at,
            )
            assert created is False
            assert len(journal.session_orders(conn, s.session_id)) == n_orders
        finally:
            venue.close()
    # re-running the whole replay is a no-op
    again_run = paper_run(
        w.url,
        w.spec,
        w.data,
        reference_run.start,
        reference_run.end,
        settings=w.settings(),
        data_dir=w.data_dir,
        capital=Decimal(100_000),
        latency_ms=500,
        label="reference",
    )
    assert again_run.cycles == []
    assert ledger_acceptances(w, s.venue_account_id) == ledger_acceptances(w, s.venue_account_id)
    with w.conn() as conn:
        assert len(journal.session_orders(conn, s.session_id)) == n_orders


class _LostResponseVenue(PaperExchange):
    """The venue accepts the order but the response is lost (timeout) on the first attempt."""

    seen: set[str]

    def submit(self, intent: OrderIntent) -> Any:
        v = super().submit(intent)
        if intent.client_order_id not in self.seen:
            self.seen.add(intent.client_order_id)
            raise VenueTimeoutError("SIMULATED: response lost after acceptance")
        return v


class _NoAnswerVenue(PaperExchange):
    """The first ``fail`` submit calls time out before reaching the venue."""

    fail: int

    def submit(self, intent: OrderIntent) -> Any:
        if self.fail > 0:
            self.fail -= 1
            raise VenueTimeoutError("SIMULATED: no answer")
        return super().submit(intent)


@pytest.mark.parametrize(
    ("cls", "attrs", "attempts"),
    [
        # the timeout is resolved by asking the venue for the client order id (1 submit)
        (_LostResponseVenue, {"seen": set()}, 1),
        # nothing reached the venue: re-submitted until accepted (3rd attempt)
        (_NoAnswerVenue, {"fail": 2}, 3),
    ],
    ids=["accepted_response_lost", "not_received"],
)
def test_retry_after_timeout_is_safe(
    reference_run: ReferenceRun, cls: type[PaperExchange], attrs: dict[str, Any], attempts: int
) -> None:
    w, lbl = reference_run.world, label()
    s = run(w, lbl, venue_factory=venue_factory(cls, w, **attrs))
    sid = s.session.session_id
    assert trades(w, sid) == ref_trades_until(reference_run, s.session.last_bar_close_time)
    acc = ledger_acceptances(w, s.session.venue_account_id)
    assert acc and all(n == 1 for n in acc.values())  # never a second venue order
    with w.conn() as conn:
        assert journal.events(conn, sid, "submit_timeout")
        orders = journal.session_orders(conn, sid)
    assert all(o.status != "new" for o in orders)
    assert max(o.submit_attempts for o in orders) == attempts


def test_unknown_submission_left_new_then_recovered(reference_run: ReferenceRun) -> None:
    w, lbl = reference_run.world, label()
    # 3 timeouts = all attempts of the first order: outcome unknown, resolved next cycle
    s = run(w, lbl, venue_factory=venue_factory(_NoAnswerVenue, w, fail=3))
    sid = s.session.session_id
    with w.conn() as conn:
        assert journal.events(conn, sid, "submission_unknown")
        rec = journal.events(conn, sid, "order_recovered")
        assert rec and rec[0]["details"]["found_at_venue"] is False
        assert all(o.status != "new" for o in journal.session_orders(conn, sid))
    assert all(n == 1 for n in ledger_acceptances(w, s.session.venue_account_id).values())


# ------------------------------------------------------------------ crash recovery
class SimulatedCrashError(Exception):
    pass


class _CrashingVenue(PaperExchange):
    crash_at: int
    after: bool
    calls: int = 0

    def submit(self, intent: OrderIntent) -> Any:
        self.calls += 1
        if self.calls == self.crash_at and not self.after:
            raise SimulatedCrashError("process died after journaling, before the venue")
        v = super().submit(intent)
        if self.calls == self.crash_at and self.after:
            raise SimulatedCrashError("process died after the venue accepted")
        return v


@pytest.mark.parametrize("after", [False, True], ids=["before_venue", "after_venue"])
def test_crash_mid_run_resumes_without_duplicates(reference_run: ReferenceRun, after: bool) -> None:
    w, lbl = reference_run.world, label()
    with pytest.raises(SimulatedCrashError):
        run(w, lbl, venue_factory=venue_factory(_CrashingVenue, w, crash_at=2, after=after))
    s = run(w, lbl)  # restart: same command, same session
    sid = s.session.session_id
    assert s.session.status == "completed"
    assert trades(w, sid) == ref_trades_until(reference_run, s.session.last_bar_close_time)
    acc = ledger_acceptances(w, s.session.venue_account_id)
    with w.conn() as conn:
        orders = journal.session_orders(conn, sid)
        assert journal.events(conn, sid, "order_recovered")
        dup = conn.execute(
            """SELECT signal_id, count(*) AS n FROM execution_requests WHERE session_id=%s
               GROUP BY signal_id, purpose HAVING count(*) > 1""",
            (sid,),
        ).fetchall()
    assert dup == []
    assert all(n == 1 for n in acc.values())
    assert set(acc) == {o.client_order_id for o in orders if o.parent_order_id is None} | {
        o.client_order_id for o in orders if o.parent_order_id is not None
    }


# ------------------------------------------------------------------ accounting / reports
def test_attribution_identities(reference_run: ReferenceRun) -> None:
    w, s = reference_run.world, reference_run.summary
    h = s.health
    assert h is not None
    a = h.attribution
    assert a["gross_pnl"] == pytest.approx(a["net_pnl"] + a["fees"] + a["slippage"] + a["funding"])
    assert a["net_pnl"] == pytest.approx(a["end_equity"] - a["start_equity"])
    sid = s.session.session_id
    with w.conn() as conn:
        fills = conn.execute(
            "SELECT sum(fee) AS fee, sum(slippage_cost) AS slip FROM fills WHERE session_id=%s",
            (sid,),
        ).fetchone()
        funding = conn.execute(
            "SELECT coalesce(sum(amount_quote), 0) AS f FROM funding_payments WHERE session_id=%s",
            (sid,),
        ).fetchone()
        last = conn.execute(
            """SELECT * FROM execution_equity WHERE session_id=%s
               ORDER BY bar_close_time DESC LIMIT 1""",
            (sid,),
        ).fetchone()
        outcomes = journal.session_outcomes(conn, sid)
    assert last["fees_cum"] == fills["fee"]
    assert last["slippage_cum"] == fills["slip"]
    assert last["funding_cum"] == funding["f"] and funding["f"] != 0
    assert a["fees"] == pytest.approx(float(fills["fee"]))
    for o in outcomes:
        assert o.gross_pnl_quote == pytest.approx(
            o.net_pnl_quote + o.fees_quote + o.slippage_quote + o.funding_quote, abs=1e-6
        )


def test_health_reports_satisfy_engine06_paper_evidence(fresh_promoted: World) -> None:
    # a dedicated strategy version with exactly one paper session (Engine 06 collects the
    # evidence of ALL sessions of a version)
    w = fresh_promoted
    s = run(w, "evidence", end=hours(3500))
    sid, ver = w.spec.strategy_id, w.spec.version
    with w.conn() as conn:
        since = lifecycle.paper_since(conn, sid, ver)
        ev = collect_paper_evidence(conn, sid, ver, since)
        n_reports = conn.execute(
            "SELECT count(*) AS n FROM strategy_health_reports WHERE session_id=%s",
            (s.session.session_id,),
        ).fetchone()["n"]
    # weekly cumulative reports over 41.6 days: 5 full weeks + the final partial period
    assert n_reports == 5 + 1
    assert len(ev.health_reports) == n_reports
    assert len(ev.trade_outcomes) == len(trades(w, s.session.session_id)) > 0
    a = assess_paper_evidence(ev)
    gates = {g.gate: g for g in a.gates}
    for name in (
        "records_match_version",
        "duration_days",
        "latest_status_ok",
        "no_halt_or_pause_recommendation",
        "max_drawdown",
        "max_abs_deviation_z",
        "expectancy_t",
    ):
        assert gates[name].passed, (name, gates[name])
    # honest: < 20 round trips in ~6 weeks of synthetic data -> not enough evidence yet
    assert gates["trade_count"].value == float(len(ev.trade_outcomes))
    assert a.passed == gates["trade_count"].passed
    hr = s.health
    assert hr is not None and hr.expected_source["ref"].startswith("ValidationReport:")
    assert hr.report.status in ("healthy", "watch")
    assert hr.quality.fill_rate == 1.0

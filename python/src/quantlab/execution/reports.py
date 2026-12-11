"""Performance attribution, ExecutionQualityReport, StrategyHealthReport and
ResearchFeedbackTask generation (Feedback and Research Task Generator).

**Attribution** (quote currency, per round trip and per period, from the journal):
``gross = net + fees + slippage + funding`` (gross = PnL at reference prices before costs;
funding > 0 = paid). Period totals come from the cumulative columns of ``execution_equity``.

**Execution quality** (entry/exit orders of the period):
* ``avg_slippage_bps`` - observed: mean adverse ``|fill - reference| / reference`` in bps of the
  venue fills (paper: the venue applies the cost model, so it equals the model by construction;
  live: the real fills).
* ``expected_slippage_bps`` - the cost model's quote for the same fills (``slippage_bps`` the
  model produced from decision-time inputs).
* implementation shortfall vs the **decision price** (signal bar close) is reported in ``notes``
  (it adds the close -> next open move, which the model does not try to predict).
* ``avg_fee_bps`` = fees / traded notional; ``avg_latency_ms`` = order submission - signal bar
  close (paper: the configured latency assumption); ``fill_rate`` = filled / submitted
  entry+exit orders; ``rejections`` = risk-rejected requests + venue-rejected orders.

**Strategy health** compares the observed paper metrics with the *validated* expectation:
Engine 06 ``ValidationReport.out_of_sample_metrics`` (latest passing report of the exact
version); if none exists, the latest completed Engine 05 event-driven backtest of the version is
used and labelled "unvalidated". Deviations (z = (observed - expected) / standard error):

* ``sharpe``: SE of an annualised Sharpe over ``n`` bars ``sqrt((1 + SR_bar^2 / 2) / n) *
  sqrt(bars_per_year)`` (Lo 2002, iid approximation);
* ``win_rate``: binomial SE ``sqrt(p (1 - p) / n_trades)``;
* ``trade_frequency``: Poisson, expected count ``trade_count_exp / bars_exp * bars_obs``;
* ``max_drawdown``: flagged (no z) when observed > max(1.5 x expected, expected + 0.05).

Status: ``halted`` if the session is halted or the kill switch is engaged; ``degraded`` if any
|z| >= 3 or the drawdown flag is raised; ``watch`` if any |z| >= 2, no expectation exists or
fewer than ``MIN_TRADES`` trades were closed (insufficient evidence); else ``healthy``. Every
flagged deviation becomes a ``ResearchFeedbackTask`` (deterministic id; idempotent).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import psycopg
from psycopg.types.json import Jsonb

from quantlab.common import contract_store
from quantlab.common.hashing import deterministic_id
from quantlab.common.timeutils import interval_delta, to_iso_z
from quantlab.contracts import from_payload, to_payload
from quantlab.contracts.generated.execution_quality_report_schema import ExecutionQualityReport
from quantlab.contracts.generated.research_feedback_task_schema import ResearchFeedbackTask
from quantlab.contracts.generated.strategy_health_report_schema import StrategyHealthReport
from quantlab.execution import journal
from quantlab.execution.journal import Session
from quantlab.risk import read_kill_switch
from quantlab.sim import bars_per_year, performance_metrics

MIN_TRADES = 10
Z_WATCH = 2.0
Z_DEGRADED = 3.0


def _f(x: Any) -> float | None:
    if x is None:
        return None
    v = float(x)
    return v if math.isfinite(v) else None


# ------------------------------------------------------------------------- observed metrics
def observed_metrics(
    conn: psycopg.Connection[Any], session: Session, start: datetime, end: datetime
) -> tuple[dict[str, Any], dict[str, float]]:
    """(``PerformanceMetrics`` payload, attribution totals) of the session over [start, end)."""
    rows = journal.session_equity(conn, session.session_id, start, end)
    prev = conn.execute(
        """SELECT * FROM execution_equity WHERE session_id=%s AND bar_close_time <= %s
           ORDER BY bar_close_time DESC LIMIT 1""",
        (session.session_id, start),
    ).fetchone()
    base = {
        "equity": session.initial_capital,
        "fees_cum": Decimal(0),
        "slippage_cum": Decimal(0),
        "funding_cum": Decimal(0),
        "traded_notional_cum": Decimal(0),
    }
    if prev is not None:
        base = {k: prev[k] for k in base}
    outcomes = journal.session_outcomes(conn, session.session_id, start, end)
    last = rows[-1] if rows else base
    fees = float(last["fees_cum"] - base["fees_cum"])
    slip = float(last["slippage_cum"] - base["slippage_cum"])
    fund = float(last["funding_cum"] - base["funding_cum"])
    metrics = performance_metrics(
        [float(r["equity"]) for r in rows],
        float(base["equity"]),
        interval_delta(session.timeframe).total_seconds(),
        [o.net_pnl_quote for o in outcomes],
        fees=fees,
        slippage=slip,
        funding=fund,
        traded_notional=float(last["traded_notional_cum"] - base["traded_notional_cum"]),
        in_market=[bool(r["in_market"]) for r in rows],
    )
    end_equity = float(last["equity"])
    attribution = {
        "start_equity": float(base["equity"]),
        "end_equity": end_equity,
        "net_pnl": end_equity - float(base["equity"]),
        "fees": fees,
        "slippage": slip,
        "funding": fund,
        "gross_pnl": end_equity - float(base["equity"]) + fees + slip + fund,
        "closed_trades_net_pnl": float(sum(o.net_pnl_quote for o in outcomes)),
    }
    return metrics, attribution


# ------------------------------------------------------------------------- expectations
def expected_metrics(
    conn: psycopg.Connection[Any], strategy_id: str, version: str
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """(expected PerformanceMetrics, source ref). Validation OOS first, backtest second."""
    row = conn.execute(
        """SELECT record_key, payload FROM contract_records
           WHERE contract_type='ValidationReport'
             AND payload -> 'strategy' ->> 'strategy_id' = %s
             AND payload -> 'strategy' ->> 'strategy_version' = %s
             AND payload ->> 'decision' = 'pass'
             AND payload -> 'out_of_sample_metrics' IS NOT NULL
             AND jsonb_typeof(payload -> 'out_of_sample_metrics') = 'object'
           ORDER BY created_at DESC LIMIT 1""",
        (strategy_id, version),
    ).fetchone()
    if row is not None:
        return dict(row["payload"]["out_of_sample_metrics"]), {
            "kind": "contract",
            "ref": f"ValidationReport:{row['record_key']}",
            "label": "validated out-of-sample metrics (Engine 06)",
        }
    bt = conn.execute(
        """SELECT run_id, metrics FROM backtest_runs
           WHERE strategy_id=%s AND version=%s AND status='completed'
             AND engine='event_driven' AND metrics IS NOT NULL
           ORDER BY created_at DESC LIMIT 1""",
        (strategy_id, version),
    ).fetchone()
    if bt is not None:
        return dict(bt["metrics"]), {
            "kind": "experiment_run",
            "ref": str(bt["run_id"]),
            "label": "UNVALIDATED: latest Engine 05 event-driven backtest (no passing "
            "ValidationReport found)",
        }
    return None, {"kind": "other", "ref": "none", "label": "no expectation available"}


# ------------------------------------------------------------------------- deviations
@dataclass(frozen=True)
class Deviation:
    metric: str
    expected: float | None
    observed: float | None
    z_score: float | None
    flagged: bool
    message: str

    def payload(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "expected": self.expected,
            "observed": self.observed,
            "z_score": self.z_score,
            "message": self.message,
        }


def deviations(obs: dict[str, Any], exp: dict[str, Any], bar_seconds: float) -> list[Deviation]:
    out: list[Deviation] = []
    n_bars = int(obs.get("bars") or 0)
    n_trades = int(obs.get("trade_count") or 0)
    bpy = bars_per_year(bar_seconds)

    def z_dev(metric: str, e: float | None, o: float | None, se: float | None, what: str) -> None:
        if e is None or o is None or se is None or se <= 0:
            out.append(Deviation(metric, e, o, None, False, f"{what}: not comparable (missing)"))
            return
        z = (o - e) / se
        flagged = abs(z) >= Z_WATCH
        out.append(
            Deviation(
                metric,
                e,
                o,
                z,
                flagged,
                f"{what}: observed {o:.4g} vs expected {e:.4g} (z={z:.2f})"
                + (" - DEVIATION" if flagged else ""),
            )
        )

    sr_e, sr_o = _f(exp.get("sharpe")), _f(obs.get("sharpe"))
    se_sr = None
    if sr_e is not None and n_bars >= 2:
        sr_bar = sr_e / math.sqrt(bpy)
        se_sr = math.sqrt((1 + 0.5 * sr_bar**2) / n_bars) * math.sqrt(bpy)
    z_dev("sharpe", sr_e, sr_o, se_sr, "annualised Sharpe")

    p, wr_o = _f(exp.get("win_rate")), _f(obs.get("win_rate"))
    se_wr = math.sqrt(p * (1 - p) / n_trades) if p is not None and n_trades > 0 else None
    z_dev("win_rate", p, wr_o, se_wr, f"win rate over {n_trades} trades")

    e_tc, e_bars = exp.get("trade_count"), exp.get("bars")
    lam_n = None
    if e_tc is not None and e_bars:
        lam_n = float(e_tc) / float(e_bars) * n_bars
    z_dev(
        "trade_frequency",
        lam_n,
        float(n_trades),
        math.sqrt(lam_n) if lam_n else None,
        f"closed trades in {n_bars} bars",
    )

    dd_e, dd_o = _f(exp.get("max_drawdown")), _f(obs.get("max_drawdown"))
    if dd_e is not None and dd_o is not None:
        limit = max(1.5 * dd_e, dd_e + 0.05)
        flagged = dd_o > limit
        out.append(
            Deviation(
                "max_drawdown",
                dd_e,
                dd_o,
                None,
                flagged,
                f"max drawdown {dd_o:.2%} vs expected {dd_e:.2%} (flag above {limit:.2%})"
                + (" - DEVIATION" if flagged else ""),
            )
        )
    return out


# ------------------------------------------------------------------------- reports
def execution_quality_report(
    conn: psycopg.Connection[Any], session: Session, start: datetime, end: datetime
) -> ExecutionQualityReport:
    orders = conn.execute(
        """SELECT o.*, r.decision_price, s.bar_close_time AS signal_bar_close
           FROM orders o JOIN execution_requests r USING (request_id)
           JOIN strategy_signals s ON s.signal_id = r.signal_id
           WHERE o.session_id=%s AND o.purpose IN ('entry', 'exit')
             AND o.created_at >= %s AND o.created_at < %s""",
        (session.session_id, start, end),
    ).fetchall()
    fills = conn.execute(
        """SELECT f.*, o.purpose, o.request_id, r.decision_price
           FROM fills f JOIN orders o USING (order_id)
           JOIN execution_requests r ON r.request_id = o.request_id
           WHERE f.session_id=%s AND f.filled_at >= %s AND f.filled_at < %s""",
        (session.session_id, start, end),
    ).fetchall()
    rejected_risk = conn.execute(
        """SELECT count(*) AS n FROM execution_requests WHERE session_id=%s
             AND decision='reject' AND created_at >= %s AND created_at < %s""",
        (session.session_id, start, end),
    ).fetchone()
    submitted = [o for o in orders if o["status"] != "new"]
    filled = [o for o in submitted if o["status"] == "filled"]
    venue_rejected = sum(1 for o in orders if o["status"] == "rejected")
    entry_exit = [f for f in fills if f["purpose"] in ("entry", "exit")]
    notional = sum((Decimal(f["quantity"]) * Decimal(f["price"]) for f in fills), start=Decimal(0))
    fees = sum((Decimal(f["fee"]) for f in fills), start=Decimal(0))
    obs = [
        float(
            abs(Decimal(f["price"]) - Decimal(f["reference_price"])) / Decimal(f["reference_price"])
        )
        * 1e4
        for f in fills
    ]
    model = [float(f["slippage_bps"]) for f in fills]
    shortfall = [
        float(
            (Decimal(f["price"]) - Decimal(f["decision_price"]))
            / Decimal(f["decision_price"])
            * (1 if f["side"] == "buy" else -1)
        )
        * 1e4
        for f in entry_exit
    ]
    latency = [
        (o["submitted_at"] - o["signal_bar_close"]).total_seconds() * 1000
        for o in submitted
        if o["submitted_at"] is not None
    ]
    notes = [
        f"mode {session.mode}; latency assumption {session.latency_ms} ms (signal bar close -> "
        "venue); market orders priced at the next bar open +/- modelled slippage",
        "paper venue applies the Engine 05 cost model, so observed venue slippage equals the "
        "model by construction; compare live fills against expected_slippage_bps",
    ]
    if shortfall:
        notes.append(
            f"implementation shortfall vs decision price (signal bar close): mean "
            f"{np.mean(shortfall):.2f} bps, std {np.std(shortfall):.2f} bps over "
            f"{len(shortfall)} entry/exit fills (includes the close->open move)"
        )
    stops = [f for f in fills if f["purpose"] in ("stop_loss", "take_profit")]
    if stops:
        notes.append(f"{len(stops)} protective stop / take-profit fills (venue-side brackets)")
    rid = deterministic_id("eqr", session.session_id, to_iso_z(start), to_iso_z(end))
    return from_payload(
        ExecutionQualityReport,
        {
            "schema_version": "1.0.0",
            "report_id": rid,
            "strategy": {
                "strategy_id": session.strategy_id,
                "strategy_version": session.strategy_version,
            },
            "mode": session.mode,
            "period": {"start": to_iso_z(start), "end": to_iso_z(end)},
            "order_count": len(orders),
            "fill_rate": len(filled) / len(submitted) if submitted else None,
            "avg_slippage_bps": _f(np.mean(obs)) if obs else None,
            "expected_slippage_bps": _f(np.mean(model)) if model else None,
            "avg_fee_bps": _f(fees / notional * 10_000) if notional else None,
            "avg_latency_ms": _f(np.mean(latency)) if latency else None,
            "rejections": int(rejected_risk["n"] if rejected_risk else 0) + venue_rejected,
            "notes": notes,
            "provenance": journal.prov(
                [{"kind": "other", "ref": f"execution_session:{session.session_id}"}], at=end
            ),
        },
    )


@dataclass(frozen=True)
class HealthResult:
    report: StrategyHealthReport
    attribution: dict[str, float]
    expected_source: dict[str, Any]
    tasks: list[ResearchFeedbackTask]
    quality: ExecutionQualityReport


def strategy_health_report(
    conn: psycopg.Connection[Any],
    session: Session,
    start: datetime,
    end: datetime,
    data_dir: Path,
    *,
    persist: bool = True,
) -> HealthResult:
    obs, attribution = observed_metrics(conn, session, start, end)
    exp, source = expected_metrics(conn, session.strategy_id, session.strategy_version)
    bar_seconds = interval_delta(session.timeframe).total_seconds()
    devs = deviations(obs, exp, bar_seconds) if exp is not None else []
    ks = read_kill_switch(conn, data_dir)
    zs = [abs(d.z_score) for d in devs if d.z_score is not None]
    dd_flag = any(d.flagged and d.metric == "max_drawdown" for d in devs)
    n_trades = int(obs["trade_count"])
    if session.status == "halted" or ks.engaged:
        status, action = "halted", "pause"
    elif dd_flag or any(z >= Z_DEGRADED for z in zs):
        status, action = "degraded", "pause" if dd_flag else "investigate"
    elif exp is None or n_trades < MIN_TRADES or any(z >= Z_WATCH for z in zs):
        status = "watch"
        action = "investigate" if any(z >= Z_WATCH for z in zs) else "none"
    else:
        status, action = "healthy", "none"
    extra: list[dict[str, Any]] = []
    if exp is None:
        extra.append(
            {
                "metric": "expected_metrics",
                "expected": None,
                "observed": None,
                "z_score": None,
                "message": "no validated (or backtest) expectation exists for this version",
            }
        )
    if n_trades < MIN_TRADES:
        extra.append(
            {
                "metric": "sample_size",
                "expected": float(MIN_TRADES),
                "observed": float(n_trades),
                "z_score": None,
                "message": f"only {n_trades} closed trades (< {MIN_TRADES}): insufficient evidence",
            }
        )
    if session.status == "halted":
        extra.append(
            {
                "metric": "session_status",
                "expected": None,
                "observed": None,
                "z_score": None,
                "message": f"session halted: {session.halt_reason}",
            }
        )
    if ks.engaged:
        extra.append(
            {
                "metric": "kill_switch",
                "expected": None,
                "observed": None,
                "z_score": None,
                "message": f"kill switch engaged ({ks.source}): {ks.reason}",
            }
        )
    rid = deterministic_id("shr", session.session_id, to_iso_z(start), to_iso_z(end))
    quality = execution_quality_report(conn, session, start, end)
    report = from_payload(
        StrategyHealthReport,
        {
            "schema_version": "1.0.0",
            "report_id": rid,
            "strategy": {
                "strategy_id": session.strategy_id,
                "strategy_version": session.strategy_version,
            },
            "mode": session.mode,
            "period": {"start": to_iso_z(start), "end": to_iso_z(end)},
            "observed_metrics": obs,
            "expected_metrics": exp,
            "status": status,
            "deviations": [d.payload() for d in devs] + extra,
            "recommended_action": action,
            "provenance": journal.prov(
                [
                    {"kind": "other", "ref": f"execution_session:{session.session_id}"},
                    {"kind": source["kind"], "ref": source["ref"]},
                    {"kind": "contract", "ref": f"ExecutionQualityReport:{quality.report_id}"},
                ],
                at=end,
                notes=f"expected metrics: {source['label']}; attribution {attribution}",
            ),
        },
    )
    tasks = feedback_tasks(report, devs, exp is None, quality)
    if persist:
        with conn.transaction():
            conn.execute(
                """INSERT INTO strategy_health_reports (report_id, session_id, strategy_id,
                       strategy_version, mode, period_start, period_end, status,
                       recommended_action, payload)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (report_id) DO NOTHING""",
                (
                    report.report_id,
                    session.session_id,
                    session.strategy_id,
                    session.strategy_version,
                    session.mode,
                    start,
                    end,
                    status,
                    action,
                    Jsonb(to_payload(report)),
                ),
            )
            _publish_once(conn, report)
            _publish_once(conn, quality)
            for t in tasks:
                _publish_once(conn, t)
    return HealthResult(report, attribution, source, tasks, quality)


def _publish_once(conn: psycopg.Connection[Any], model: Any) -> None:
    """Publish unless a record with this key already exists (reports are regenerated with a
    fresh provenance timestamp; the first one stays authoritative)."""
    try:
        with conn.transaction():
            contract_store.publish(conn, model)
    except contract_store.ImmutableRecordError:
        pass


def feedback_tasks(
    report: StrategyHealthReport,
    devs: list[Deviation],
    no_expectation: bool,
    quality: ExecutionQualityReport,
) -> list[ResearchFeedbackTask]:
    strategy = report.strategy.model_dump(mode="json")
    out: list[ResearchFeedbackTask] = []

    def task(metric: str, title: str, desc: str, priority: str, target: str, src: str) -> None:  # noqa: PLR0917
        out.append(
            from_payload(
                ResearchFeedbackTask,
                {
                    "schema_version": "1.0.0",
                    "task_id": deterministic_id("rft", report.report_id, metric),
                    "source_type": src,
                    "source_id": report.report_id
                    if src == "strategy_health"
                    else quality.report_id,
                    "strategy": strategy,
                    "title": title,
                    "description": desc,
                    "priority": priority,
                    "target_engine": target,
                    "status": "open",
                    "provenance": journal.prov(
                        [{"kind": "contract", "ref": f"StrategyHealthReport:{report.report_id}"}],
                        at=report.provenance.created_at,
                    ),
                },
            )
        )

    sv = f"{report.strategy.strategy_id}@{report.strategy.strategy_version}"
    for d in devs:
        if not d.flagged:
            continue
        severe = d.metric == "max_drawdown" or (
            d.z_score is not None and abs(d.z_score) >= Z_DEGRADED
        )
        target = "engine06" if d.metric == "max_drawdown" else "engine05"
        task(
            d.metric,
            f"{sv} {report.mode}: {d.metric} deviates from validated expectation",
            f"{d.message}. Period {report.period.start}..{report.period.end}. Check regime mix, "
            "cost assumptions and whether the edge decayed; re-run validation on recent data.",
            "high" if severe else "medium",
            target,
            "strategy_health",
        )
    if no_expectation:
        task(
            "expected_metrics",
            f"{sv}: no validated out-of-sample expectation to compare {report.mode} results with",
            "Engine 06 should publish a ValidationReport (out-of-sample metrics) for this exact "
            "version so paper/live health can be judged against validated expectations.",
            "medium",
            "engine06",
            "strategy_health",
        )
    if (
        quality.avg_slippage_bps is not None
        and quality.expected_slippage_bps is not None
        and quality.avg_slippage_bps > 1.5 * quality.expected_slippage_bps + 1.0
    ):
        task(
            "slippage",
            f"{sv} {report.mode}: observed slippage above the cost model",
            f"observed {quality.avg_slippage_bps:.2f} bps vs expected "
            f"{quality.expected_slippage_bps:.2f} bps; recalibrate the slippage model.",
            "medium",
            "engine05",
            "execution_quality",
        )
    return out

"""Markdown reports generated from **stored** runs (never from in-memory results)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import psycopg

from quantlab.strategy.candidates import list_candidates
from quantlab.strategy.registry import get_spec, list_versions, rejections
from quantlab.strategy.runs import get_run, list_runs
from quantlab.strategy.search import parameter_trial_count


def _pct(x: Any) -> str:
    return "n/a" if x is None else f"{100 * float(x):.2f}%"


def _num(x: Any, nd: int = 2) -> str:
    return "n/a" if x is None else f"{float(x):,.{nd}f}"


def run_table(runs: Sequence[dict[str, Any]]) -> list[str]:
    lines = [
        "| run | strategy | engine | window | net | gross | CAGR | Sharpe | Sortino | max DD | PF | trades | win | exposure | turnover |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in runs:
        m = r.get("metrics") or {}
        lines.append(
            f"| `{r['run_id']}` | {r['strategy_id']} {r['version']} | {r['engine']} | "
            f"{r['time_start']:%Y-%m-%d} - {r['time_end']:%Y-%m-%d} | {_pct(m.get('net_return'))} | "
            f"{_pct(m.get('gross_return'))} | {_pct(m.get('cagr'))} | {_num(m.get('sharpe'))} | "
            f"{_num(m.get('sortino'))} | {_pct(m.get('max_drawdown'))} | {_num(m.get('profit_factor'))} | "
            f"{m.get('trade_count', 'n/a')} | {_pct(m.get('win_rate'))} | {_pct(m.get('exposure'))} | "
            f"{_num(m.get('turnover'), 1)}x |"
        )
    return lines


def cost_table(runs: Sequence[dict[str, Any]]) -> list[str]:
    lines = [
        "| run | strategy | initial capital | gross PnL | fees | slippage | funding | net PnL | costs / gross PnL |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in runs:
        m = r.get("metrics") or {}
        cap = float(r.get("initial_capital") or r["request"]["initial_capital_quote"])
        fees, slip, fund = (
            float(m.get(k) or 0.0) for k in ("fees_paid", "slippage_paid", "funding_paid")
        )
        net = (m.get("net_return") or 0.0) * cap
        gross = net + fees + slip + fund
        ratio = "n/a" if gross <= 0 else f"{100 * (fees + slip + fund) / gross:.0f}%"
        lines.append(
            f"| `{r['run_id']}` | {r['strategy_id']} | {cap:,.0f} | {gross:,.0f} | {fees:,.0f} | "
            f"{slip:,.0f} | {fund:,.0f} | {net:,.0f} | {ratio} |"
        )
    return lines


def regime_table(run: dict[str, Any]) -> list[str]:
    rb = run.get("regime_breakdown") or {}
    if not rb:
        return ["(no regime breakdown)"]
    lines = [
        "| regime (at bar close) | bars | share | compounded return | Sharpe | exposure | trades entered | trade win rate | trade net PnL |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for lab, v in sorted(rb.items()):
        lines.append(
            f"| {lab} | {v.get('bars')} | {_pct(v.get('share_of_bars'))} | {_pct(v.get('compounded_return'))} | "
            f"{_num(v.get('sharpe'))} | {_pct(v.get('exposure'))} | {v.get('trades_entered', 0)} | "
            f"{_pct(v.get('trade_win_rate'))} | {_num(v.get('trade_net_pnl'), 0)} |"
        )
    return lines


def render_report(
    conn: psycopg.Connection[Any],
    *,
    run_ids: Sequence[str] | None = None,
    strategy_id: str | None = None,
    title: str = "Strategy research report",
) -> str:
    """Report over explicit ``run_ids`` or the latest non-search runs of ``strategy_id``."""
    if run_ids:
        runs = [r for rid in run_ids if (r := get_run(conn, rid)) is not None]
    else:
        listed = list_runs(conn, strategy_id, limit=50)
        runs = [
            r
            for x in listed
            if x["purpose"] != "param_search" and (r := get_run(conn, x["run_id"])) is not None
        ]
    out = [f"# {title}", ""]
    out += [
        "Exploratory, **in-sample** backtests produced by Engine 05. They are research inputs, "
        "not evidence of an edge: no out-of-sample, walk-forward or cost-stress validation has "
        "been done here (Engine 06), and every additional parameter set tried raises the bar "
        "for significance (see trial counts).",
        "",
    ]
    failed = [r for r in runs if r["status"] != "completed"]
    runs = [r for r in runs if r["status"] == "completed"]
    if runs:
        out += [
            "## Performance (net of all modelled costs unless stated)",
            "",
            *run_table(runs),
            "",
        ]
        out += ["## Gross vs net: cost breakdown (quote currency, USDT)", "", *cost_table(runs), ""]
        first = runs[0]
        out += [
            f"Cost assumptions of the first run: `{first['cost_assumptions']}`",
            "",
        ]
        warnings = []
        for r in runs:
            d = r.get("diagnostics") or {}
            if d.get("funding_gap_warning"):
                warnings.append(
                    f"- `{r['run_id']}` ({r['strategy_id']}): {d['funding_gap_warning']}"
                )
            for u in d.get("unavailable") or []:
                warnings.append(f"- `{r['run_id']}` ({r['strategy_id']}): unavailable input - {u}")
            if d.get("rejected_orders"):
                warnings.append(
                    f"- `{r['run_id']}`: {d['rejected_orders']} orders below exchange minimums"
                )
            if d.get("slippage_fallbacks"):
                warnings.append(
                    f"- `{r['run_id']}`: {d['slippage_fallbacks']} fills used base slippage (volatility input unavailable)"
                )
        if warnings:
            out += ["## Data and simulation caveats", "", *warnings, ""]
        out += ["## Per-regime breakdown (Engine 04 rules model labels)", ""]
        for r in runs:
            out += [
                f"### {r['strategy_id']} {r['version']} - `{r['run_id']}`",
                "",
                *regime_table(r),
                "",
            ]
    if failed:
        out += ["## Failed runs (kept)", ""]
        out += [
            f"- `{r['run_id']}` {r['strategy_id']} {r['version']}: {r['error']}" for r in failed
        ]
        out.append("")
    ids = sorted({(r["strategy_id"], r["version"]) for r in runs + failed})
    if strategy_id and not ids:
        ids = [(v["strategy_id"], v["version"]) for v in list_versions(conn, strategy_id)]
    for sid, ver in ids:
        spec = get_spec(conn, sid, ver)
        if spec is None:
            continue
        out += [f"## {sid} {ver} - {spec.name}", ""]
        out += [
            f"Family `{spec.family}`, {spec.instrument.symbol} {spec.instrument.market_type} "
            f"{spec.timeframe} (context {spec.context_timeframe}), code "
            f"`{spec.code_ref.module}:{spec.code_ref.entrypoint}` @ `{spec.code_ref.code_commit}`; "
            f"parent {spec.parent_version.root if spec.parent_version else None}; "
            f"change reason: {spec.change_reason}. Parameter sets evaluated for {sid}: "
            f"{parameter_trial_count(conn, sid)}.",
            "",
            "| parameter | value | rationale | research ref |",
            "|---|---|---|---|",
        ]
        out += [
            f"| {p.name} | {p.value} | {p.rationale} | {p.research_ref} |" for p in spec.parameters
        ]
        out.append("")
    rej = [r for r in rejections(conn) if not strategy_id or r["strategy_id"] == strategy_id]
    if rej:
        out += ["## Rejected versions (preserved)", ""]
        out += [
            f"- {r['strategy_id']} {r['version']} by {r['actor']} at {r['created_at']:%Y-%m-%d}: {r['reason']}"
            for r in rej
        ]
        out.append("")
    cands = list_candidates(conn, strategy_id)
    if cands:
        out += ["## Candidates proposed to Engine 06", ""]
        out += [
            f"- `{c['candidate_id']}` {c['strategy_id']} {c['version']} requests `{c['requested_stage']}`, "
            f"rank score {_num(c['rank_score'])} ({c['parameter_trials']} parameter sets evaluated)"
            for c in cands
        ]
        out.append("")
    return "\n".join(out)

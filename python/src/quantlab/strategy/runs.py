"""Backtest interface: ``BacktestRequest`` -> run -> stored ``backtest_runs`` row.

Each stored run records: the request contract, the dataset refs + SHA-256 actually read, code
commit, effective parameters (+ hash), cost assumptions incl. slippage model parameters, seed,
``PerformanceMetrics``, a per-regime breakdown and diagnostics. The equity curve and the trade
list (``TradeOutcome`` payloads, mode ``backtest``) are written as derived Parquet datasets
through :class:`~quantlab.common.datasets.DatasetStore` (immutable, hash-verified).

Failed runs are recorded too (``status='failed'`` + error) and then re-raised as
:class:`BacktestRunFailedError`.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import numpy as np
import polars as pl
import psycopg
from psycopg.types.json import Jsonb

from quantlab.common import contract_store
from quantlab.common.datasets import DatasetStore
from quantlab.common.hashing import deterministic_id, new_id
from quantlab.common.provenance import code_commit, provenance
from quantlab.common.timeutils import ensure_utc, to_iso_z
from quantlab.contracts import from_payload, to_payload
from quantlab.contracts.generated.backtest_request_schema import BacktestRequest
from quantlab.contracts.generated.strategy_specification_schema import StrategySpecification
from quantlab.contracts.generated.trade_outcome_schema import TradeOutcome
from quantlab.sim import CostModel, SlippageParams, TradeRecord, decimal_str, sharpe_ratio
from quantlab.sim.metrics import bar_returns, bars_per_year
from quantlab.strategy.backtest import BacktestResult, Engine, run_backtest
from quantlab.strategy.data import StrategyData, load_strategy_data
from quantlab.strategy.registry import parse_actor, require_spec
from quantlab.strategy.signals import feature_refs_of, signal_from_record, store_signal
from quantlab.strategy.spec import load_impl

PRODUCER = "engine05.strategy.backtest"
PRODUCER_VERSION = "1.0.0"
PURPOSES = ("exploration", "param_search", "validation", "report")


class BacktestRunFailedError(RuntimeError):
    def __init__(self, run_id: str, error: str) -> None:
        super().__init__(f"backtest run {run_id} failed: {error}")
        self.run_id = run_id
        self.error = error


@dataclass(frozen=True)
class StoredRun:
    run_id: str
    request: BacktestRequest
    result: BacktestResult
    equity_ref: dict[str, Any] | None
    trades_ref: dict[str, Any] | None
    regime_breakdown: dict[str, Any]


def build_request(
    spec: StrategySpecification,
    data: StrategyData,
    start: datetime,
    end: datetime,
    *,
    engine: Engine = "event_driven",
    costs: CostModel | None = None,
    initial_capital: float = 100_000.0,
    overrides: Iterable[Mapping[str, Any]] = (),
    random_seed: int | None = None,
    notes: str | None = None,
) -> BacktestRequest:
    """``BacktestRequest`` for exactly this spec version, datasets and assumptions."""
    cm = costs or CostModel.from_assumptions(spec.cost_assumptions)
    payload = {
        "schema_version": "1.0.0",
        "request_id": new_id("btreq"),
        "strategy": {"strategy_id": spec.strategy_id, "strategy_version": spec.version},
        "datasets": list(data.dataset_refs),
        "time_range": {"start": to_iso_z(start), "end": to_iso_z(end)},
        "cost_assumptions": cm.assumptions(),
        "initial_capital_quote": initial_capital,
        "engine": engine,
        "parameter_overrides": [dict(o) for o in overrides],
        "random_seed": random_seed,
        "provenance": provenance(PRODUCER, PRODUCER_VERSION, data.source_refs(), notes=notes),
    }
    return from_payload(BacktestRequest, payload)


def regime_breakdown(result: BacktestResult) -> dict[str, Any]:
    """Per regime label (at bar close): bars, share, compounded return and annualised Sharpe of
    the bars in that regime; trades grouped by regime at entry (count, win rate, net PnL)."""
    eq = result.equity
    if eq.height == 0:
        return {}
    r = bar_returns(eq["equity"].to_numpy(), result.initial_capital)
    labels = [lab or "unknown" for lab in eq["regime_label"].to_list()]
    bar_s = (eq["close_time"][0] - eq["open_time"][0]).total_seconds()
    bpy = bars_per_year(bar_s)
    out: dict[str, Any] = {}
    lab_arr = np.asarray(labels, dtype=object)
    for lab in sorted(set(labels)):
        m = lab_arr == lab
        rr = r[m]
        out[lab] = {
            "bars": int(m.sum()),
            "share_of_bars": float(m.mean()),
            "compounded_return": float(np.prod(1 + rr[np.isfinite(rr)]) - 1),
            "sharpe": sharpe_ratio(rr, bpy),
            "exposure": float(eq["in_market"].to_numpy()[m].mean()),
            "trades_entered": 0,
            "trade_win_rate": None,
            "trade_net_pnl": 0.0,
        }
    by: dict[str, list[float]] = {}
    for t in result.trades:
        lab = str(t.meta.get("regime_label") or "unknown")
        by.setdefault(lab, []).append(float(t.net_pnl))
    for lab, pnl in by.items():
        entry = out.setdefault(
            lab,
            {
                "bars": 0,
                "share_of_bars": 0.0,
                "compounded_return": None,
                "sharpe": None,
                "exposure": None,
            },
        )
        entry["trades_entered"] = len(pnl)
        entry["trade_win_rate"] = sum(p > 0 for p in pnl) / len(pnl)
        entry["trade_net_pnl"] = float(sum(pnl))
    return out


def trade_outcomes(
    spec: StrategySpecification,
    trades: Iterable[TradeRecord],
    run_id: str,
    sources: list[dict[str, Any]],
) -> list[TradeOutcome]:
    """Round trips as ``TradeOutcome`` contracts (mode ``backtest``)."""
    out: list[TradeOutcome] = []
    for t in trades:
        payload = {
            "schema_version": "1.0.0",
            "outcome_id": deterministic_id("to", run_id, t.trade_id),
            "strategy": {"strategy_id": spec.strategy_id, "strategy_version": spec.version},
            "mode": "backtest",
            "instrument": spec.instrument.model_dump(mode="json"),
            "direction": t.direction,
            "entry_time": to_iso_z(t.entry_time),
            "exit_time": to_iso_z(t.exit_time),
            "entry_price": decimal_str(t.entry_price),
            "exit_price": decimal_str(t.exit_price),
            "quantity": decimal_str(t.quantity),
            "gross_pnl_quote": float(t.gross_pnl),
            "fees_quote": float(t.fees),
            "slippage_quote": float(t.slippage),
            "funding_quote": float(t.funding),
            "net_pnl_quote": float(t.net_pnl),
            "return_pct": t.return_pct,
            "holding_bars": max(0, t.holding_bars),
            "regime_label_at_entry": t.meta.get("regime_label"),
            "exit_reason": t.exit_reason,
            "signal_ids": list(t.signal_ids),
            "order_ids": list(t.order_ids),
            "provenance": provenance(
                PRODUCER,
                PRODUCER_VERSION,
                [
                    *sources,
                    {
                        "kind": "experiment_run",
                        "ref": run_id,
                        "content_hash": None,
                        "retrieved_at": None,
                    },
                ],
                created_at=t.exit_time,
            ),
        }
        out.append(from_payload(TradeOutcome, payload))
    return out


def trades_frame(outcomes: list[TradeOutcome]) -> pl.DataFrame:
    rows = []
    for o in outcomes:
        p = to_payload(o)
        rows.append(
            {
                "outcome_id": p["outcome_id"],
                "direction": p["direction"],
                "entry_time": o.entry_time,
                "exit_time": o.exit_time,
                "entry_price": p["entry_price"],
                "exit_price": p["exit_price"],
                "quantity": p["quantity"],
                "gross_pnl_quote": p["gross_pnl_quote"],
                "fees_quote": p["fees_quote"],
                "slippage_quote": p["slippage_quote"],
                "funding_quote": p["funding_quote"],
                "net_pnl_quote": p["net_pnl_quote"],
                "return_pct": p["return_pct"],
                "holding_bars": p["holding_bars"],
                "regime_label_at_entry": p["regime_label_at_entry"],
                "exit_reason": p["exit_reason"],
                "payload": json.dumps(p, sort_keys=True),
            }
        )
    schema = pl.Schema(
        {
            "outcome_id": pl.String(),
            "direction": pl.String(),
            "entry_time": pl.Datetime("us", "UTC"),
            "exit_time": pl.Datetime("us", "UTC"),
            "entry_price": pl.String(),
            "exit_price": pl.String(),
            "quantity": pl.String(),
            "gross_pnl_quote": pl.Float64(),
            "fees_quote": pl.Float64(),
            "slippage_quote": pl.Float64(),
            "funding_quote": pl.Float64(),
            "net_pnl_quote": pl.Float64(),
            "return_pct": pl.Float64(),
            "holding_bars": pl.Int64(),
            "regime_label_at_entry": pl.String(),
            "exit_reason": pl.String(),
            "payload": pl.String(),
        }
    )
    return pl.DataFrame(rows, schema=schema)


def _clean(obj: Any) -> Any:
    """JSON-safe copy (non-finite floats -> None)."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {str(k): _clean(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [_clean(v) for v in obj]
    return obj


def execute(
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    request: BacktestRequest,
    *,
    data: StrategyData | None = None,
    purpose: str = "exploration",
    actor: str = "system:engine05",
    store_artifacts: bool = True,
    store_signals: bool | None = None,
    param_search_id: str | None = None,
    slippage_params: SlippageParams | None = None,
) -> StoredRun:
    """Run ``request`` and persist it (see module docstring)."""
    if purpose not in PURPOSES:
        raise ValueError(f"purpose must be one of {PURPOSES}")
    parse_actor(actor)
    spec = require_spec(conn, request.strategy.strategy_id, request.strategy.strategy_version)
    req_payload = to_payload(request)
    run_id = new_id("bt")
    start = ensure_utc(request.time_range.start)
    end = ensure_utc(request.time_range.end)
    try:
        with conn.transaction():
            if data is None:
                pins = {d.dataset_id: d.dataset_version for d in request.datasets}
                data = load_strategy_data(conn, store, spec, end=end, pinned=pins)
            requested = {d.dataset_id: d.content_hash for d in request.datasets}
            for ref in data.dataset_refs:
                want = requested.get(ref["dataset_id"])
                if want is not None and want != ref["content_hash"]:
                    raise ValueError(
                        f"dataset {ref['dataset_id']} content differs from the request"
                    )
            costs = CostModel.from_assumptions(request.cost_assumptions, slippage_params)
            overrides = [o.model_dump(mode="json") for o in request.parameter_overrides]
            result = run_backtest(
                spec,
                data,
                start,
                end,
                engine=request.engine,
                costs=costs,
                initial_capital=request.initial_capital_quote,
                overrides=overrides,
                signal_scope=request.request_id,
            )
            breakdown = regime_breakdown(result)
            outcomes = trade_outcomes(spec, result.trades, run_id, data.source_refs())
            equity_ref = trades_ref = None
            if store_artifacts:
                parents = list(data.dataset_refs)
                equity_ref = store.write(
                    conn,
                    dataset_id=f"backtest_equity.{spec.strategy_id}.{run_id}",
                    dataset_kind="backtest_equity",
                    layer="derived",
                    frame=result.equity,
                    schema_version="backtest_equity/1",
                    sort_by=["open_time"],
                    time_column="open_time",
                    instrument_id=data.instrument_id,
                    timeframe=spec.timeframe,
                    parent_refs=parents,
                    metadata={"run_id": run_id},
                ).ref()
                trades_ref = store.write(
                    conn,
                    dataset_id=f"backtest_trades.{spec.strategy_id}.{run_id}",
                    dataset_kind="backtest_trades",
                    layer="derived",
                    frame=trades_frame(outcomes),
                    schema_version="trade_outcomes/1",
                    sort_by=["entry_time", "outcome_id"],
                    time_column="entry_time",
                    instrument_id=data.instrument_id,
                    timeframe=spec.timeframe,
                    parent_refs=parents,
                    metadata={"run_id": run_id, "contract": "TradeOutcome"},
                ).ref()
            contract_store.publish(conn, request)
            conn.execute(
                """INSERT INTO backtest_runs (run_id, request_id, strategy_id, version, engine,
                       purpose, status, time_start, time_end, request, datasets, code_commit,
                       params, params_hash, cost_assumptions, initial_capital, random_seed,
                       metrics, regime_breakdown, diagnostics, equity_ref, trades_ref,
                       trade_count, param_search_id, created_by)
                   VALUES (%s,%s,%s,%s,%s,%s,'completed',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                           %s,%s,%s,%s,%s)""",
                (
                    run_id,
                    request.request_id,
                    spec.strategy_id,
                    spec.version,
                    request.engine,
                    purpose,
                    start,
                    end,
                    Jsonb(req_payload),
                    Jsonb(data.dataset_refs),
                    code_commit(),
                    Jsonb(result.params),
                    result.params_hash,
                    Jsonb(result.costs),
                    request.initial_capital_quote,
                    request.random_seed,
                    Jsonb(_clean(result.metrics)),
                    Jsonb(_clean(breakdown)),
                    Jsonb(_clean({**result.diagnostics, "unavailable": data.unavailable})),
                    Jsonb(equity_ref) if equity_ref else None,
                    Jsonb(trades_ref) if trades_ref else None,
                    len(result.trades),
                    param_search_id,
                    actor,
                ),
            )
            if (
                store_signals
                if store_signals is not None
                else request.engine == "event_driven" and purpose != "param_search"
            ):
                impl = load_impl(spec)
                refs = feature_refs_of(impl)
                for rec in result.decisions:
                    sig = signal_from_record(
                        spec, rec, mode="backtest", feature_refs=refs, sources=data.source_refs()
                    )
                    store_signal(conn, sig, backtest_run_id=run_id)
    except Exception as exc:
        _record_failure(conn, run_id, request, req_payload, purpose, actor, param_search_id, exc)
        raise BacktestRunFailedError(run_id, f"{type(exc).__name__}: {exc}") from exc
    return StoredRun(run_id, request, result, equity_ref, trades_ref, breakdown)


def _record_failure(  # noqa: PLR0917
    conn: psycopg.Connection[Any],
    run_id: str,
    request: BacktestRequest,
    req_payload: dict[str, Any],
    purpose: str,
    actor: str,
    param_search_id: str | None,
    exc: Exception,
) -> None:
    with conn.transaction():
        conn.execute(
            """INSERT INTO backtest_runs (run_id, request_id, strategy_id, version, engine, purpose,
                   status, time_start, time_end, request, datasets, code_commit, params,
                   params_hash, cost_assumptions, initial_capital, random_seed, error,
                   param_search_id, created_by)
               VALUES (%s,%s,%s,%s,%s,%s,'failed',%s,%s,%s,%s,%s,%s,'',%s,%s,%s,%s,%s,%s)""",
            (
                run_id,
                request.request_id,
                request.strategy.strategy_id,
                request.strategy.strategy_version,
                request.engine,
                purpose,
                request.time_range.start,
                request.time_range.end,
                Jsonb(req_payload),
                Jsonb(req_payload["datasets"]),
                code_commit(),
                Jsonb({o["name"]: o["value"] for o in req_payload["parameter_overrides"]}),
                Jsonb(req_payload["cost_assumptions"]),
                request.initial_capital_quote,
                request.random_seed,
                f"{type(exc).__name__}: {exc}",
                param_search_id,
                actor,
            ),
        )


# ---- queries ------------------------------------------------------------------------------
def get_run(conn: psycopg.Connection[Any], run_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM backtest_runs WHERE run_id=%s", (run_id,)).fetchone()
    return None if row is None else dict(row)


def list_runs(
    conn: psycopg.Connection[Any],
    strategy_id: str | None = None,
    version: str | None = None,
    *,
    purpose: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT run_id, strategy_id, version, engine, purpose, status, time_start, time_end,
                  metrics, trade_count, params_hash, cost_assumptions, diagnostics, error, created_at
           FROM backtest_runs
           WHERE (%(s)s::text IS NULL OR strategy_id=%(s)s) AND (%(v)s::text IS NULL OR version=%(v)s)
             AND (%(p)s::text IS NULL OR purpose=%(p)s)
           ORDER BY created_at DESC LIMIT %(n)s""",
        {"s": strategy_id, "v": version, "p": purpose, "n": limit},
    ).fetchall()
    return [dict(r) for r in rows]


def load_equity(store: DatasetStore, run: Mapping[str, Any]) -> pl.DataFrame | None:
    ref = run.get("equity_ref")
    return None if not ref else store.read(ref)


def load_trade_outcomes(store: DatasetStore, run: Mapping[str, Any]) -> list[TradeOutcome]:
    ref = run.get("trades_ref")
    if not ref:
        return []
    frame = store.read(ref)
    return [from_payload(TradeOutcome, json.loads(p)) for p in frame["payload"].to_list()]

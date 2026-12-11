"""Backtest engines: ``event_driven`` (reference) and ``vectorized`` (fast exploration).

Both engines share everything that defines the *strategy*: the feature frame (computed
column-wise on the full history available at ``end``, so warm-up does not depend on the
window), the implementation's ``decide`` and the regime gate. They differ only in execution:

``event_driven``
    Bar-by-bar :class:`quantlab.sim.Simulator`: ``Decimal`` prices/quantities, exchange lot and
    tick rounding, minimum quantity/notional, order objects, conservative OHLC fill rules,
    intrabar stops with worst-case ordering, funding at actual funding timestamps. This is the
    reference for execution realism.

``vectorized``
    Float fast path for parameter exploration: features and rules evaluated column-wise; the
    position path needs one O(n) float pass because stops and maximum holding make positions
    path dependent; the same fill rules are re-implemented in floats *without* lot/tick rounding
    and exchange minimums (sizes are exact fractions of equity). Equity, costs and metrics are
    computed array-wise.

Documented differences (``tests/strategy/test_engine_consistency.py`` checks the tolerance):
lot rounding (event-driven trades slightly smaller quantities: floor to 0.001 BTC), tick
rounding of slipped fills and stop prices, and orders below exchange minimums (skipped by the
event-driven engine only). With equal inputs they agree to within ~0.1 % of equity.

Timing: the decision for bar ``t`` uses row ``t`` (closed bar) and is executed at ``t+1`` open
at the earliest. No decision is made at the last bar of the window; a position still open at
the end is closed at the last close (``end_of_data``, taker fee + slippage).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

import numpy as np
import polars as pl

from quantlab.common.timeutils import ensure_utc, interval_delta
from quantlab.contracts.generated.strategy_specification_schema import StrategySpecification
from quantlab.sim import (
    Bar,
    CostModel,
    FundingSchedule,
    InstrumentSpec,
    MarketContext,
    Order,
    Simulator,
    TradeRecord,
    instrument_spec,
    performance_metrics,
    to_decimal,
)
from quantlab.strategy.base import (
    Decision,
    ParamValue,
    PositionView,
    RegimeGate,
    Row,
    StrategyImpl,
    column_arrays,
)
from quantlab.strategy.data import StrategyData
from quantlab.strategy.signals import signal_identity
from quantlab.strategy.spec import effective_params, load_impl, params_hash

Engine = Literal["vectorized", "event_driven"]
ENGINES: tuple[Engine, ...] = ("vectorized", "event_driven")


class BacktestError(RuntimeError):
    pass


@dataclass(frozen=True)
class DecisionRecord:
    """A non-hold decision (= a ``StrategySignal``) and what the engine did with it."""

    bar_open_time: datetime
    bar_close_time: datetime
    decision: Decision
    regime_label: str | None
    features: dict[str, float | None]
    signal_id: str
    idempotency_key: str
    executed: bool
    note: str = ""


@dataclass
class BacktestResult:
    strategy_id: str
    strategy_version: str
    engine: Engine
    instrument_id: str
    timeframe: str
    start: datetime
    end: datetime
    initial_capital: float
    params: dict[str, ParamValue]
    params_hash: str
    costs: dict[str, Any]
    metrics: dict[str, Any]
    equity: pl.DataFrame
    trades: list[TradeRecord]
    decisions: list[DecisionRecord]
    diagnostics: dict[str, Any] = field(default_factory=dict)


# ---- shared decision step -----------------------------------------------------------------
def gated_decision(
    impl: StrategyImpl,
    row: Row,
    pos: PositionView,
    params: Mapping[str, ParamValue],
    gate: RegimeGate,
) -> tuple[Decision, str | None]:
    """``impl.decide`` + engine-level guards. Returns (decision, block note)."""
    d = impl.decide(row, pos, params)
    if d.is_entry and pos.side != 0:
        return Decision(
            "hold", pos.exposure, "entry ignored: already in a position"
        ), "entry_while_open"
    if d.is_exit and (pos.side == 0 or (d.action == "exit_long") != (pos.side > 0)):
        return Decision(
            "hold", pos.exposure, "exit ignored: no matching position"
        ), "exit_without_position"
    if d.is_entry:
        label = row.s("regime_label") if row.has("regime_label") else None
        if not gate.allows(label):
            return (
                Decision(
                    "hold",
                    0.0,
                    f"entry blocked by regime constraints ({label or 'unknown'})",
                    (*d.rule_ids, "regime_gate"),
                ),
                "regime_blocked",
            )
        if not math.isfinite(d.target_exposure) or d.target_exposure == 0:
            return Decision("hold", 0.0, "entry skipped: size unavailable"), "size_unavailable"
        if (d.action == "enter_long") != (d.target_exposure > 0):
            raise BacktestError(f"{d.action} with target_exposure {d.target_exposure}")
        if abs(d.target_exposure) > 1:
            raise BacktestError("target_exposure must be within [-1, 1] (fraction of equity)")
    return d, None


def prepare_frame(
    spec: StrategySpecification,
    data: StrategyData,
    params: Mapping[str, ParamValue],
    impl: StrategyImpl | None = None,
) -> pl.DataFrame:
    impl = impl or load_impl(spec)
    return impl.features(data.base, params, data.inputs())


def _window_indices(frame: pl.DataFrame, start: datetime, end: datetime) -> np.ndarray:
    ot = frame["open_time"]
    ct = frame["close_time"]
    mask = (ot >= ensure_utc(start)) & (ct <= ensure_utc(end))
    idx = np.flatnonzero(mask.to_numpy())
    if idx.size < 2:
        raise BacktestError(f"fewer than 2 closed bars in [{start}, {end})")
    return idx


def _ctx(cols: Mapping[str, np.ndarray], i: int) -> MarketContext | None:
    if i < 0:
        return None
    atr = float(cols["atr_pct_14"][i]) if "atr_pct_14" in cols else math.nan
    qv = float(cols["quote_volume"][i])
    return MarketContext(atr if math.isfinite(atr) else None, qv if math.isfinite(qv) else None)


def _features(impl: StrategyImpl, row: Row) -> dict[str, float | None]:
    out: dict[str, float | None] = {}
    for sf in impl.signal_features:
        v = row.f(sf.column) if row.has(sf.column) else math.nan
        out[sf.column] = v if math.isfinite(v) else None
    return out


@dataclass
class _Tracker:
    """Entry / exit bookkeeping for :class:`PositionView` (shared by both engines)."""

    entry_k: int | None = None
    exit_k: int | None = None
    last_exit_reason: str | None = None

    def view(self, k: int, side: int, entry_price: float | None, exposure: float) -> PositionView:
        return PositionView(
            side=side,
            bars_held=(k - self.entry_k + 1) if side != 0 and self.entry_k is not None else 0,
            entry_price=entry_price,
            bars_since_exit=None if self.exit_k is None else k - self.exit_k,
            last_exit_reason=self.last_exit_reason,
            exposure=exposure,
        )


# ---- public entry point -------------------------------------------------------------------
def run_backtest(
    spec: StrategySpecification,
    data: StrategyData,
    start: datetime,
    end: datetime,
    *,
    engine: Engine = "event_driven",
    costs: CostModel | None = None,
    initial_capital: float = 100_000.0,
    overrides: Iterable[Mapping[str, Any]] = (),
    instrument: InstrumentSpec | None = None,
    mode: str = "backtest",
    signal_scope: str | None = None,
) -> BacktestResult:
    """Pure backtest of ``spec`` on ``data`` over ``[start, end)`` (no I/O)."""
    if engine not in ENGINES:
        raise BacktestError(f"unknown engine {engine}")
    if (
        data.instrument_id
        != f"{spec.instrument.venue}:{spec.instrument.market_type}:{spec.instrument.symbol}"
    ):
        raise BacktestError("data instrument does not match the spec")
    if data.timeframe != spec.timeframe:
        raise BacktestError("data timeframe does not match the spec")
    impl = load_impl(spec)
    params = effective_params(spec, overrides)
    phash = params_hash(params)
    cost_model = costs or CostModel.from_assumptions(spec.cost_assumptions)
    inst = instrument or instrument_spec(data.instrument_id)
    frame = prepare_frame(spec, data, params, impl)
    idx = _window_indices(frame, start, end)
    cols = column_arrays(frame)
    gate = RegimeGate.from_spec(spec.regime_constraints.model_dump())
    runner = _run_event_driven if engine == "event_driven" else _run_vectorized
    equity, trades, decisions, diag = runner(
        spec,
        impl,
        params,
        phash,
        gate,
        cols,
        idx,
        data,
        cost_model,
        inst,
        initial_capital,
        (mode, signal_scope),
    )
    bar_seconds = interval_delta(spec.timeframe).total_seconds()
    metrics = performance_metrics(
        equity["equity"].to_numpy(),
        initial_capital,
        bar_seconds,
        [float(t.net_pnl) for t in trades],
        fees=float(equity["fees_cum"][-1]),
        slippage=float(equity["slippage_cum"][-1]),
        funding=float(equity["funding_cum"][-1]),
        traded_notional=float(diag.pop("traded_notional")),
        in_market=equity["in_market"].to_numpy(),
    )
    cov = data.funding_coverage_end()
    last_close = equity["close_time"][-1]
    diag["funding_events_available_until"] = None if cov is None else cov.isoformat()
    if (
        spec.instrument.market_type == "usdm_perp"
        and cost_model.include_funding
        and (cov is None or cov < last_close - interval_delta("1d"))
    ):
        diag["funding_gap_warning"] = (
            "funding data ends before the window end: funding after "
            f"{cov} is NOT charged (unavailable, not estimated)"
        )
    diag["regime_unavailable"] = [u for u in data.unavailable if u.startswith("regime")]
    diag["regime_model"] = data.regime_model
    return BacktestResult(
        strategy_id=spec.strategy_id,
        strategy_version=spec.version,
        engine=engine,
        instrument_id=data.instrument_id,
        timeframe=spec.timeframe,
        start=ensure_utc(start),
        end=ensure_utc(end),
        initial_capital=initial_capital,
        params=params,
        params_hash=phash,
        costs=cost_model.config(),
        metrics=metrics,
        equity=equity,
        trades=trades,
        decisions=decisions,
        diagnostics=diag,
    )


def _record(  # noqa: PLR0917
    spec: StrategySpecification,
    impl: StrategyImpl,
    phash: str,
    scope: tuple[str, str | None],
    row: Row,
    cols: Mapping[str, np.ndarray],
    d: Decision,
    executed: bool,
    note: str = "",
) -> DecisionRecord:
    close_time = row.t("close_time")
    sid, key = signal_identity(
        spec.strategy_id, spec.version, phash, scope[0], close_time, scope[1]
    )
    return DecisionRecord(
        bar_open_time=row.t("open_time"),
        bar_close_time=close_time,
        decision=d,
        regime_label=row.s("regime_label") if "regime_label" in cols else None,
        features=_features(impl, row),
        signal_id=sid,
        idempotency_key=key,
        executed=executed,
        note=note,
    )


def _equity_frame(rows: list[dict[str, Any]]) -> pl.DataFrame:
    return pl.DataFrame(
        rows,
        schema={
            "open_time": pl.Datetime("us", "UTC"),
            "close_time": pl.Datetime("us", "UTC"),
            "close": pl.Float64,
            "equity": pl.Float64,
            "cash": pl.Float64,
            "position": pl.Float64,
            "in_market": pl.Boolean,
            "fees_cum": pl.Float64,
            "slippage_cum": pl.Float64,
            "funding_cum": pl.Float64,
            "regime_label": pl.String,
        },
    )


# ---- event-driven -------------------------------------------------------------------------
def _run_event_driven(  # noqa: PLR0917
    spec: StrategySpecification,
    impl: StrategyImpl,
    params: Mapping[str, ParamValue],
    phash: str,
    gate: RegimeGate,
    cols: Mapping[str, np.ndarray],
    idx: np.ndarray,
    data: StrategyData,
    costs: CostModel,
    inst: InstrumentSpec,
    capital: float,
    scope: tuple[str, str | None],
) -> tuple[pl.DataFrame, list[TradeRecord], list[DecisionRecord], dict[str, Any]]:
    sim = Simulator(inst, costs, to_decimal(capital))
    sched = FundingSchedule(data.funding_events())
    first_open = cols["open_time"][idx[0]]
    sched.skip_until(first_open)
    tracker = _Tracker()
    decisions: list[DecisionRecord] = []
    blocked: dict[str, int] = {}
    labels: list[str | None] = []
    last = len(idx) - 1
    for k, i in enumerate(idx):
        bar = Bar(
            cols["open_time"][i],
            cols["close_time"][i],
            to_decimal(float(cols["open"][i])),
            to_decimal(float(cols["high"][i])),
            to_decimal(float(cols["low"][i])),
            to_decimal(float(cols["close"][i])),
        )
        n_trades = len(sim.portfolio.trades)
        pos_before = sim.position
        sim.process_bar(bar, _ctx(cols, i - 1), sched.due(bar.open_time))
        closed = sim.portfolio.trades[n_trades:]
        if closed:
            tracker.exit_k, tracker.last_exit_reason = k, closed[-1].exit_reason
        pos = sim.position
        if pos != 0 and (pos_before == 0 or closed):
            tracker.entry_k = k
        row = Row(cols, int(i))
        labels.append(row.s("regime_label") if "regime_label" in cols else None)
        if k == last:
            break
        equity = sim.equity(bar.close)
        side = 1 if pos > 0 else (-1 if pos < 0 else 0)
        ep = sim.portfolio.open_trade_entry_price
        pv = tracker.view(
            k,
            side,
            None if ep is None else float(ep),
            float(pos * bar.close / equity) if equity > 0 else 0.0,
        )
        d, note = gated_decision(impl, row, pv, params, gate)
        if note:
            blocked[note] = blocked.get(note, 0) + 1
        if d.action == "hold":
            continue
        rec_note, executed = "", True
        sid, _ = signal_identity(
            spec.strategy_id, spec.version, phash, scope[0], bar.close_time, scope[1]
        )
        if d.is_entry:
            qty = inst.round_qty(to_decimal(abs(d.target_exposure)) * equity / bar.close)
            if equity <= 0 or not inst.is_tradeable(qty, bar.close):
                executed, rec_note = False, "size below exchange minimums after lot rounding"
            else:
                sim.submit(
                    Order(
                        order_id=sim.next_order_id(),
                        side="buy" if d.action == "enter_long" else "sell",
                        qty=qty,
                        order_type="market",
                        purpose="entry",
                        submitted_at=bar.close_time,
                        signal_id=sid,
                        stop_distance=None
                        if d.stop_distance is None
                        else to_decimal(d.stop_distance),
                        take_profit_distance=None
                        if d.take_profit_distance is None
                        else to_decimal(d.take_profit_distance),
                        meta={
                            "regime_label": labels[-1],
                            "signal_bar_close": bar.close_time.isoformat(),
                        },
                    )
                )
        else:
            sim.submit(
                Order(
                    order_id=sim.next_order_id(),
                    side="sell" if pos > 0 else "buy",
                    qty=abs(pos),
                    order_type="market",
                    purpose="exit",
                    submitted_at=bar.close_time,
                    reduce_only=True,
                    reason=d.exit_reason,
                    signal_id=sid,
                )
            )
        decisions.append(_record(spec, impl, phash, scope, row, cols, d, executed, rec_note))
    sim.liquidate_at_close("end_of_data", _ctx(cols, int(idx[-1])))
    eq_rows = [
        {
            "open_time": p.open_time,
            "close_time": p.close_time,
            "close": float(p.close),
            "equity": float(p.equity),
            "cash": float(p.cash),
            "position": float(p.position),
            "in_market": p.in_market,
            "fees_cum": float(p.fees_cum),
            "slippage_cum": float(p.slippage_cum),
            "funding_cum": float(p.funding_cum),
            "regime_label": labels[j],
        }
        for j, p in enumerate(sim.equity_curve)
    ]
    diag: dict[str, Any] = {
        "traded_notional": float(sim.portfolio.traded_notional),
        "slippage_fallbacks": sim.stats.slippage_fallbacks,
        "rejected_orders": len(sim.stats.rejected_orders),
        "blocked_decisions": blocked,
        "fills": len(sim.fills),
    }
    return _equity_frame(eq_rows), list(sim.portfolio.trades), decisions, diag


# ---- vectorized (float) -------------------------------------------------------------------
@dataclass
class _FTrade:
    direction: int
    entry_time: datetime
    qty: float
    entry_px: float
    entry_ref: float
    fees: float
    slippage: float
    signal_ids: list[str]
    meta: dict[str, Any]
    funding: float = 0.0


def _run_vectorized(  # noqa: PLR0917
    spec: StrategySpecification,
    impl: StrategyImpl,
    params: Mapping[str, ParamValue],
    phash: str,
    gate: RegimeGate,
    cols: Mapping[str, np.ndarray],
    idx: np.ndarray,
    data: StrategyData,
    costs: CostModel,
    inst: InstrumentSpec,
    capital: float,
    scope: tuple[str, str | None],
) -> tuple[pl.DataFrame, list[TradeRecord], list[DecisionRecord], dict[str, Any]]:
    o_, h_, l_, c_ = (np.asarray(cols[k], dtype=float) for k in ("open", "high", "low", "close"))
    ot, ct = cols["open_time"], cols["close_time"]
    events = sorted(((e.time, float(e.rate)) for e in data.funding_events()), key=lambda x: x[0])
    fi = 0
    while fi < len(events) and events[fi][0] < ot[idx[0]]:
        fi += 1
    perp = inst.is_perpetual and costs.include_funding
    n = len(idx)
    cash_flow = np.zeros(n)  # all cash flows booked in bar k
    q_close = np.zeros(n)
    in_mkt = np.zeros(n, dtype=bool)
    fees_k, slip_k, fund_k = np.zeros(n), np.zeros(n), np.zeros(n)
    cash, q = capital, 0.0
    traded = 0.0
    pending: tuple[Decision, str, dict[str, Any]] | None = None
    stop_px = tp_px = None
    trade: _FTrade | None = None
    trades: list[TradeRecord] = []
    decisions: list[DecisionRecord] = []
    blocked: dict[str, int] = {}
    labels: list[str | None] = []
    tracker = _Tracker()
    bar_s = (ct[idx[0]] - ot[idx[0]]).total_seconds()
    fb = 0

    def fill(  # noqa: PLR0917
        k: int, side: int, qty: float, ref: float, liq: str, ctx: MarketContext | None
    ) -> float:
        nonlocal cash, q, traded, fb
        if liq == "taker":
            quote = costs.slippage(qty * ref, ctx)
            fb += int(quote.fallback)
            px = ref * (1 + side * quote.bps / 10_000)
        else:
            px = ref
        fee = qty * px * costs.fee_bps("taker" if liq == "taker" else "maker") / 10_000
        flow = -side * qty * px - fee
        cash += flow
        cash_flow[k] += flow
        fees_k[k] += fee
        slip_k[k] += abs(px - ref) * qty
        traded += qty * px
        q += side * qty
        return px

    def close_trade(  # noqa: PLR0917
        k: int, px: float, ref: float, reason: str, t: datetime, slip: float, fee: float
    ) -> None:
        nonlocal trade, stop_px, tp_px
        assert trade is not None
        d = trade.direction
        net = d * (px - trade.entry_px) * trade.qty - trade.fees - fee - trade.funding
        gross = d * (ref - trade.entry_ref) * trade.qty
        trades.append(
            TradeRecord(
                trade_id=f"T{len(trades) + 1:06d}",
                direction="long" if d > 0 else "short",
                entry_time=trade.entry_time,
                exit_time=t,
                entry_price=to_decimal(trade.entry_px),
                exit_price=to_decimal(px),
                quantity=to_decimal(trade.qty),
                entry_notional=to_decimal(trade.qty * trade.entry_px),
                gross_pnl=to_decimal(gross),
                fees=to_decimal(trade.fees + fee),
                slippage=to_decimal(trade.slippage + slip),
                funding=to_decimal(trade.funding),
                net_pnl=to_decimal(net),
                holding_bars=round((t - trade.entry_time).total_seconds() / bar_s),
                exit_reason=reason,
                signal_ids=tuple(trade.signal_ids),
                order_ids=(),
                meta=trade.meta,
            )
        )
        trade, stop_px, tp_px = None, None, None
        tracker.exit_k, tracker.last_exit_reason = k, reason

    def exit_all(  # noqa: PLR0917
        k: int, ref: float, liq: str, reason: str, t: datetime, ctx: MarketContext | None
    ) -> None:
        assert trade is not None
        side = -trade.direction
        f0, s0 = fees_k[k], slip_k[k]
        px = fill(k, side, abs(q), ref, liq, ctx)
        close_trade(k, px, ref, reason, t, slip_k[k] - s0, fees_k[k] - f0)

    for k, i in enumerate(idx):
        o, h, lo, c = float(o_[i]), float(h_[i]), float(l_[i]), float(c_[i])
        start_q = q
        ctx = _ctx(cols, int(i) - 1)
        while fi < len(events) and events[fi][0] <= ot[i]:
            if perp and q != 0:
                pay = q * o * events[fi][1]
                cash -= pay
                cash_flow[k] -= pay
                fund_k[k] += pay
                if trade is not None:
                    trade.funding += pay
            fi += 1
        filled = False
        if pending is not None:
            d, sid, meta = pending
            pending = None
            filled = True
            if d.is_entry:
                side = 1 if d.action == "enter_long" else -1
                qty = abs(d.target_exposure) * meta.pop("equity") / meta.pop("price")
                f0, s0 = fees_k[k], slip_k[k]
                px = fill(k, side, qty, o, "taker", ctx)
                trade = _FTrade(
                    side, ot[i], qty, px, o, fees_k[k] - f0, slip_k[k] - s0, [sid], meta
                )
                tracker.entry_k = k
                stop_px = None if d.stop_distance is None else px - side * d.stop_distance
                tp_px = (
                    None if d.take_profit_distance is None else px + side * d.take_profit_distance
                )
            elif trade is not None:
                trade.signal_ids.append(sid)
                exit_all(k, o, "taker", d.exit_reason, ot[i], ctx)
        if trade is not None and (stop_px is not None or tp_px is not None):
            d_ = trade.direction
            s_ref = None
            if stop_px is not None:
                if d_ > 0:
                    s_ref = o if o <= stop_px else (stop_px if lo <= stop_px else None)
                else:
                    s_ref = o if o >= stop_px else (stop_px if h >= stop_px else None)
            t_ref = None
            if tp_px is not None:
                t_ref = tp_px if ((d_ > 0 and h > tp_px) or (d_ < 0 and lo < tp_px)) else None
            if s_ref is not None:
                exit_all(k, s_ref, "taker", "stop_loss", ct[i], ctx)
                filled = True
            elif t_ref is not None:
                exit_all(k, t_ref, "maker", "take_profit", ct[i], ctx)
                filled = True
        q_close[k] = q
        in_mkt[k] = start_q != 0 or q != 0 or filled
        row = Row(cols, int(i))
        labels.append(row.s("regime_label") if "regime_label" in cols else None)
        if k == n - 1:
            break
        equity = cash + q * c
        side_now = 1 if q > 0 else (-1 if q < 0 else 0)
        pv = tracker.view(
            k,
            side_now,
            None if trade is None else trade.entry_px,
            q * c / equity if equity > 0 else 0.0,
        )
        d, note = gated_decision(impl, row, pv, params, gate)
        if note:
            blocked[note] = blocked.get(note, 0) + 1
        if d.action == "hold":
            continue
        sid, _ = signal_identity(spec.strategy_id, spec.version, phash, scope[0], ct[i], scope[1])
        pending = (
            d,
            sid,
            {
                "equity": equity,
                "price": c,
                "regime_label": labels[-1],
                "signal_bar_close": ct[i].isoformat(),
            },
        )
        decisions.append(_record(spec, impl, phash, scope, row, cols, d, True))
    if trade is not None:
        k = n - 1
        exit_all(k, c_[idx[-1]], "taker", "end_of_data", ct[idx[-1]], _ctx(cols, int(idx[-1])))
        q_close[k] = q
        in_mkt[k] = True
    closes = c_[idx]
    equity_arr = capital + np.cumsum(cash_flow) + q_close * closes
    eq = pl.DataFrame(
        {
            "open_time": [ot[i] for i in idx],
            "close_time": [ct[i] for i in idx],
            "close": closes,
            "equity": equity_arr,
            "cash": capital + np.cumsum(cash_flow),
            "position": q_close,
            "in_market": in_mkt,
            "fees_cum": np.cumsum(fees_k),
            "slippage_cum": np.cumsum(slip_k),
            "funding_cum": np.cumsum(fund_k),
            "regime_label": pl.Series(labels, dtype=pl.String),
        }
    ).with_columns(pl.col("open_time", "close_time").cast(pl.Datetime("us", "UTC")))
    diag: dict[str, Any] = {
        "traded_notional": traded,
        "slippage_fallbacks": fb,
        "rejected_orders": 0,
        "blocked_decisions": blocked,
    }
    return eq, trades, decisions, diag

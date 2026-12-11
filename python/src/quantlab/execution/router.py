"""Signal Router (+ data freshness and regime constraint checks).

The router turns the **latest closed bar** into a strategy decision with Engine 05's own code:
the strategy implementation's feature frame (:func:`quantlab.strategy.backtest.prepare_frame`)
and :func:`quantlab.strategy.backtest.gated_decision` (implementation ``decide`` + engine guards
+ the spec's regime gate) - the exact path the backtests use, so paper and backtest decisions
cannot drift apart.

* Paper replay builds the feature frame once on the data available at the end of the window and
  only ever reads row ``t`` at simulated time ``close_time(t) + latency``. This is equivalent to
  recomputing at each step because every feature is causal (Engine 05 property tests; re-checked
  here by ``tests/execution/test_router.py::test_replay_frame_equals_point_in_time_signal``).
* ``paper-step`` builds the frame from data loaded ``as_of`` now and uses its last closed row.
* Signal identity is Engine 05's (``signal_identity``) scoped by the execution session:
  idempotent per strategy + version + parameters + mode + session + bar close time.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import numpy as np
import polars as pl

from quantlab.common.timeutils import ensure_utc, last_closed_open_time
from quantlab.contracts.generated.strategy_signal_schema import StrategySignal
from quantlab.contracts.generated.strategy_specification_schema import StrategySpecification
from quantlab.sim import Bar, FundingEvent, MarketContext, to_decimal
from quantlab.strategy.backtest import DecisionRecord, gated_decision, prepare_frame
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
from quantlab.strategy.signals import feature_refs_of, signal_from_record, signal_identity
from quantlab.strategy.spec import effective_params, load_impl, params_hash


@dataclass
class MarketView:
    """Closed-bar feature frame of one strategy + funding events (read-only)."""

    spec: StrategySpecification
    impl: StrategyImpl
    params: dict[str, ParamValue]
    phash: str
    gate: RegimeGate
    frame: pl.DataFrame
    cols: dict[str, np.ndarray]
    funding: list[FundingEvent]
    source_refs: list[dict[str, Any]]
    unavailable: list[str]
    funding_until: datetime | None
    _by_open: dict[datetime, int] = field(default_factory=dict)
    _by_close: dict[datetime, int] = field(default_factory=dict)

    @classmethod
    def build(
        cls,
        spec: StrategySpecification,
        data: StrategyData,
        overrides: Iterable[Mapping[str, Any]] = (),
    ) -> MarketView:
        impl = load_impl(spec)
        params = effective_params(spec, overrides)
        frame = prepare_frame(spec, data, params, impl)
        cols = column_arrays(frame)
        mv = cls(
            spec=spec,
            impl=impl,
            params=params,
            phash=params_hash(params),
            gate=RegimeGate.from_spec(spec.regime_constraints.model_dump()),
            frame=frame,
            cols=cols,
            funding=data.funding_events(),
            source_refs=data.source_refs(),
            unavailable=list(data.unavailable),
            funding_until=data.funding_coverage_end(),
        )
        mv._by_open = {t: i for i, t in enumerate(cols["open_time"])}
        mv._by_close = {t: i for i, t in enumerate(cols["close_time"])}
        return mv

    def __len__(self) -> int:
        return self.frame.height

    def open_time(self, i: int) -> datetime:
        v: datetime = self.cols["open_time"][i]
        return v

    def close_time(self, i: int) -> datetime:
        v: datetime = self.cols["close_time"][i]
        return v

    def bar(self, i: int) -> Bar | None:
        """The closed bar at row ``i`` (None for a missing / null bar - never filled)."""
        vals = [float(self.cols[k][i]) for k in ("open", "high", "low", "close")]
        if not all(math.isfinite(v) for v in vals):
            return None
        o, h, lo, c = (to_decimal(v) for v in vals)
        return Bar(self.open_time(i), self.close_time(i), o, h, lo, c)

    def ctx(self, i: int) -> MarketContext | None:
        """Slippage inputs known at decision time: row ``i`` (= the last closed bar before the
        fill bar ``i + 1``), exactly like the event-driven backtest."""
        if i < 0:
            return None
        atr = float(self.cols["atr_pct_14"][i]) if "atr_pct_14" in self.cols else math.nan
        qv = float(self.cols["quote_volume"][i])
        return MarketContext(atr if math.isfinite(atr) else None, qv if math.isfinite(qv) else None)

    def funding_due(self, bar: Bar) -> list[FundingEvent]:
        return [e for e in self.funding if e.time <= bar.open_time]

    def latest_index(self, now: datetime) -> int | None:
        """Row of the most recent bar closed at ``now`` (None if none)."""
        k = bisect_right(list(self.cols["close_time"]), ensure_utc(now))
        return None if k == 0 else k - 1

    def window(self, start: datetime, end: datetime) -> list[int]:
        """Rows with ``open_time >= start`` and ``close_time <= end`` (closed in the window)."""
        start, end = ensure_utc(start), ensure_utc(end)
        return [
            i for i in range(len(self)) if self.open_time(i) >= start and self.close_time(i) <= end
        ]

    def index_of_open(self, t: datetime) -> int | None:
        """Row of the bar opening at ``t`` (market fills are stamped at the bar open)."""
        return self._by_open.get(t)

    def index_of_close(self, t: datetime) -> int | None:
        """Row of the bar closing at ``t`` (intrabar stop / limit fills are stamped there)."""
        return self._by_close.get(t)

    def row(self, i: int) -> Row:
        return Row(self.cols, i)

    def regime_label(self, i: int) -> str | None:
        return self.row(i).s("regime_label") if "regime_label" in self.cols else None

    def features(self, i: int) -> dict[str, float | None]:
        row = self.row(i)
        out: dict[str, float | None] = {}
        for sf in self.impl.signal_features:
            v = row.f(sf.column) if row.has(sf.column) else math.nan
            out[sf.column] = v if math.isfinite(v) else None
        return out


@dataclass(frozen=True)
class RoutedSignal:
    decision: Decision
    note: str | None  # engine-level block note from gated_decision
    signal: StrategySignal | None  # None for 'hold'
    regime_label: str | None


def route_signal(
    mv: MarketView,
    i: int,
    position: PositionView,
    *,
    mode: str,
    scope: str,
    generated_at: datetime,
) -> RoutedSignal:
    """Decision for the closed bar ``i`` given the current position (Engine 05 code path)."""
    row = mv.row(i)
    d, note = gated_decision(mv.impl, row, position, mv.params, mv.gate)
    label = mv.regime_label(i)
    if d.action == "hold":
        return RoutedSignal(d, note, None, label)
    close_time = mv.close_time(i)
    sid, key = signal_identity(
        mv.spec.strategy_id, mv.spec.version, mv.phash, mode, close_time, scope
    )
    rec = DecisionRecord(
        bar_open_time=mv.open_time(i),
        bar_close_time=close_time,
        decision=d,
        regime_label=label,
        features=mv.features(i),
        signal_id=sid,
        idempotency_key=key,
        executed=True,
    )
    signal = signal_from_record(
        mv.spec,
        rec,
        mode=mode,
        feature_refs=feature_refs_of(mv.impl),
        sources=mv.source_refs,
        generated_at=generated_at,
    )
    return RoutedSignal(d, note, signal, label)


@dataclass(frozen=True)
class GateResult:
    ok: bool
    reasons: tuple[str, ...]
    details: dict[str, Any]


def check_freshness(mv: MarketView, i: int, now: datetime, max_age_seconds: float) -> GateResult:
    """Data freshness: row ``i`` must be the most recent closed bar at ``now``, not older than
    ``max_age_seconds`` (the risk policy's ``max_data_age_seconds``), with finite OHLC."""
    now = ensure_utc(now)
    reasons: list[str] = []
    close = mv.close_time(i)
    expected_open = last_closed_open_time(now, mv.spec.timeframe)
    age = (now - close).total_seconds()
    if close > now:
        reasons.append("bar not closed yet at now (look-ahead)")
    if mv.open_time(i) != expected_open:
        reasons.append(
            f"latest available closed bar opened {mv.open_time(i).isoformat()}, expected "
            f"{expected_open.isoformat()} (data stale or missing)"
        )
    if age > max_age_seconds:
        reasons.append(f"bar closed {age:.1f}s ago > max_data_age_seconds {max_age_seconds}")
    if mv.bar(i) is None:
        reasons.append("bar OHLC missing")
    return GateResult(
        not reasons,
        tuple(reasons),
        {
            "bar_close_time": close.isoformat(),
            "age_seconds": age,
            "max_age_seconds": max_age_seconds,
        },
    )


def check_regime(mv: MarketView, i: int, decision: Decision) -> GateResult:
    """Regime constraints of the spec (entries only; exits are never blocked)."""
    label = mv.regime_label(i)
    if not decision.is_entry:
        return GateResult(True, (), {"regime_label": label, "applies": False})
    ok = mv.gate.allows(label)
    return GateResult(
        ok,
        () if ok else (f"regime {label or 'unknown'} not allowed for entries",),
        {
            "regime_label": label,
            "allowed": sorted(mv.gate.allowed),
            "blocked": sorted(mv.gate.blocked),
        },
    )


__all__ = [
    "GateResult",
    "MarketView",
    "RoutedSignal",
    "check_freshness",
    "check_regime",
    "route_signal",
]

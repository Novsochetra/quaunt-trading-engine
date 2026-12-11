"""Strategy implementation interface shared by the backtest engines and paper signal generation.

A strategy implementation (registered by ``code_ref`` = module + entrypoint) is a class with:

* ``required_params``: parameter names it reads - every one must be in the spec (no hidden
  defaults in code: thresholds live only in the versioned specification).
* ``features(frame, params, inputs)``: adds its feature columns to the base frame (one row per closed
  base bar). Values at row ``t`` may use rows ``<= t`` only (property-tested).
* ``signal_features``: the feature columns reported in ``StrategySignal.features``.
* ``decide(row, position, params)``: the deterministic decision at the close of bar ``t``,
  from row ``t`` and the current position state. Its action can execute at ``t+1`` open at
  the earliest (enforced by the engines, not by the implementation).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar, Literal, Protocol

import numpy as np
import polars as pl

Action = Literal["enter_long", "enter_short", "exit_long", "exit_short", "hold"]
ParamValue = float | int | str | bool
Params = Mapping[str, ParamValue]

UNKNOWN_REGIME = "unknown"


@dataclass(frozen=True)
class Decision:
    action: Action
    target_exposure: float = 0.0  # signed fraction of equity after the action
    reason: str = ""
    rule_ids: tuple[str, ...] = ()
    stop_distance: float | None = None  # price distance from the entry fill
    take_profit_distance: float | None = None
    exit_reason: str = "signal"  # for exits: 'signal' | 'max_holding'

    @property
    def is_entry(self) -> bool:
        return self.action in ("enter_long", "enter_short")

    @property
    def is_exit(self) -> bool:
        return self.action in ("exit_long", "exit_short")


HOLD = Decision("hold", 0.0, "no rule fired")


@dataclass(frozen=True)
class PositionView:
    """Position state as seen at a bar close (from the engine, after that bar's fills)."""

    side: int = 0  # 1 long, -1 short, 0 flat
    bars_held: int = 0  # bar closes since the entry fill (entry bar counts as 1)
    entry_price: float | None = None
    bars_since_exit: int | None = None  # bar closes since the last exit (None = never)
    last_exit_reason: str | None = None
    exposure: float = 0.0  # signed notional / equity at this close


@dataclass(frozen=True)
class SignalFeature:
    column: str
    unit: str
    feature_ref: str  # 'name@version'


class Row:
    """Read-only accessor for row ``i`` of a column-array mapping (nulls -> NaN / None)."""

    __slots__ = ("_cols", "i")

    def __init__(self, cols: Mapping[str, np.ndarray], i: int) -> None:
        self._cols = cols
        self.i = i

    def has(self, name: str) -> bool:
        return name in self._cols

    def f(self, name: str) -> float:
        v = self._cols[name][self.i]
        try:
            x = float(v)
        except (TypeError, ValueError):
            return math.nan
        return x

    def s(self, name: str) -> str | None:
        v = self._cols[name][self.i]
        return None if v is None else str(v)

    def t(self, name: str) -> datetime:
        v = self._cols[name][self.i]
        assert isinstance(v, datetime)
        return v

    def ready(self, *names: str) -> bool:
        return all(math.isfinite(self.f(n)) for n in names)


def column_arrays(frame: pl.DataFrame) -> dict[str, np.ndarray]:
    out: dict[str, np.ndarray] = {}
    for name, dtype in frame.schema.items():
        s = frame[name]
        if dtype.is_numeric():
            out[name] = s.cast(pl.Float64).fill_null(np.nan).to_numpy()
        else:
            out[name] = np.asarray(s.to_list(), dtype=object)
    return out


@dataclass(frozen=True)
class FeatureInputs:
    """Raw inputs a strategy may need beyond the base frame (closed bars only)."""

    context: pl.DataFrame | None = None  # canonical context-timeframe candles
    context_timeframe: str | None = None


class StrategyImpl(Protocol):
    required_params: ClassVar[tuple[str, ...]]
    signal_features: ClassVar[tuple[SignalFeature, ...]]

    def features(
        self, frame: pl.DataFrame, params: Params, inputs: FeatureInputs
    ) -> pl.DataFrame: ...

    def decide(self, row: Row, pos: PositionView, params: Params) -> Decision: ...


# ---- parameter helpers ---------------------------------------------------------------------
class ParameterError(ValueError):
    pass


def p_float(params: Params, name: str) -> float:
    v = params[name]
    if isinstance(v, bool) or not isinstance(v, int | float):
        raise ParameterError(f"parameter {name} must be numeric, got {v!r}")
    return float(v)


def p_int(params: Params, name: str) -> int:
    v = p_float(params, name)
    if v != int(v) or v < 1:
        raise ParameterError(f"parameter {name} must be a positive integer, got {v!r}")
    return int(v)


def p_bool(params: Params, name: str) -> bool:
    v = params[name]
    if not isinstance(v, bool):
        raise ParameterError(f"parameter {name} must be boolean, got {v!r}")
    return v


@dataclass(frozen=True)
class RegimeGate:
    """Spec ``regime_constraints``: blocks *entries* (never forces exits).

    A missing label is treated as ``'unknown'``. Entry allowed iff the label is not blocked
    and (``allowed`` is empty or the label is in ``allowed``).
    """

    allowed: frozenset[str] = field(default_factory=frozenset)
    blocked: frozenset[str] = field(default_factory=frozenset)

    def allows(self, label: str | None) -> bool:
        lab = label or UNKNOWN_REGIME
        if lab in self.blocked:
            return False
        return not self.allowed or lab in self.allowed

    @classmethod
    def from_spec(cls, constraints: Mapping[str, Any]) -> RegimeGate:
        return cls(
            frozenset(constraints["allowed_regimes"]), frozenset(constraints["blocked_regimes"])
        )


def max_holding_exit(pos: PositionView, max_bars: int | None) -> Decision | None:
    if pos.side == 0 or max_bars is None or pos.bars_held < max_bars:
        return None
    action: Action = "exit_long" if pos.side > 0 else "exit_short"
    return Decision(
        action,
        0.0,
        f"max holding {max_bars} bars reached",
        ("max_holding",),
        exit_reason="max_holding",
    )

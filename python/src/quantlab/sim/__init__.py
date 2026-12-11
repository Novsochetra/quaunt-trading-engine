"""Simulation core shared by backtests (Engine 05), validation (06) and paper trading (07).

Imports only ``quantlab.common`` / ``quantlab.contracts``. Public API:

* :class:`CostModel` (from ``CostAssumptions``), :class:`SlippageParams`, :class:`MarketContext`
* :class:`InstrumentSpec`, ``BTCUSDT_PERP``, ``BTCUSDT_SPOT``, :func:`instrument_spec`
* :class:`Bar`, :class:`Order`, :class:`Fill` and the pure fill rules
  (:func:`stop_reference`, :func:`limit_reference`, :func:`stop_and_target_resolution`)
* :class:`Portfolio`, :class:`TradeRecord`
* :class:`Simulator`, :class:`FundingEvent`, :class:`FundingSchedule`, :class:`EquityPoint`
* :func:`performance_metrics`, :func:`metrics_from_simulator`, :func:`bars_per_year`
"""

from quantlab.sim.costs import CostModel, MarketContext, SlippageParams, SlippageQuote
from quantlab.sim.fills import (
    Bar,
    Fill,
    Order,
    limit_reference,
    stop_and_target_resolution,
    stop_reference,
)
from quantlab.sim.instrument import (
    BTCUSDT_PERP,
    BTCUSDT_SPOT,
    InstrumentSpec,
    decimal_str,
    instrument_spec,
    to_decimal,
)
from quantlab.sim.metrics import (
    bar_returns,
    bars_per_year,
    max_drawdown,
    metrics_from_simulator,
    performance_metrics,
    sharpe_ratio,
    sortino_ratio,
)
from quantlab.sim.portfolio import Portfolio, TradeRecord
from quantlab.sim.simulator import (
    EquityPoint,
    FundingEvent,
    FundingSchedule,
    SimulationError,
    Simulator,
)

__all__ = [
    "BTCUSDT_PERP",
    "BTCUSDT_SPOT",
    "Bar",
    "CostModel",
    "EquityPoint",
    "Fill",
    "FundingEvent",
    "FundingSchedule",
    "InstrumentSpec",
    "MarketContext",
    "Order",
    "Portfolio",
    "SimulationError",
    "Simulator",
    "SlippageParams",
    "SlippageQuote",
    "TradeRecord",
    "bar_returns",
    "bars_per_year",
    "decimal_str",
    "instrument_spec",
    "limit_reference",
    "max_drawdown",
    "metrics_from_simulator",
    "performance_metrics",
    "sharpe_ratio",
    "sortino_ratio",
    "stop_and_target_resolution",
    "stop_reference",
    "to_decimal",
]

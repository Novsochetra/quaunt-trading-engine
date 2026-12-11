"""Engine 07 - Execution & Continuous Learning: paper (and, only if fully authorised, live)
execution, trade journal, reconciliation and the feedback loop. See
``docs/engines/engine07_execution.md``.

Imports market / regime / strategy / sim / risk / validation (+ common, contracts); never ``ai``.

Public API:

* Entry points: :func:`paper_run` (historical replay, resumable), :func:`paper_step`
  (latest closed bar, cron-able), :func:`publish_health_reports`, :class:`RunSummary`.
* Workflow: :class:`ExecutionEngine`, :class:`EngineConfig`, :class:`CycleResult`.
* Venues: :class:`ExchangeAdapter` (protocol), :class:`PaperExchange`,
  :class:`BinanceUsdmExchange` (gated live skeleton), :class:`LiveTradingNotAuthorizedError`.
* Orders: :class:`OrderManager`, :func:`client_order_id`.
* Permissions: :func:`find_permission`, :func:`check_grant`.
* Reports: :func:`strategy_health_report`, :func:`execution_quality_report`.
"""

from quantlab.execution.engine import CycleResult, EngineConfig, ExecutionEngine
from quantlab.execution.live import (
    BinanceUsdmExchange,
    LiveTradingNotAuthorizedError,
    assert_live_authorized,
)
from quantlab.execution.orders import OrderManager, client_order_id
from quantlab.execution.paper import PaperExchange
from quantlab.execution.permissions import PermissionGrant, check_grant, find_permission
from quantlab.execution.reports import execution_quality_report, strategy_health_report
from quantlab.execution.service import (
    RunSummary,
    paper_run,
    paper_step,
    publish_health_reports,
)
from quantlab.execution.venue import ExchangeAdapter, VenueError, VenueTimeoutError

__all__ = [
    "BinanceUsdmExchange",
    "CycleResult",
    "EngineConfig",
    "ExchangeAdapter",
    "ExecutionEngine",
    "LiveTradingNotAuthorizedError",
    "OrderManager",
    "PaperExchange",
    "PermissionGrant",
    "RunSummary",
    "VenueError",
    "VenueTimeoutError",
    "assert_live_authorized",
    "check_grant",
    "client_order_id",
    "execution_quality_report",
    "find_permission",
    "paper_run",
    "paper_step",
    "publish_health_reports",
    "strategy_health_report",
]

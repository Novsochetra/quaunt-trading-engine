"""SYNTHETIC test inputs for the risk guard (not market data - prices are round placeholders).

``baseline_*`` builds a fully valid paper-mode scenario in which every check passes; tests then
change exactly one input.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from quantlab.common.config import Settings, load_settings
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import to_iso_z
from quantlab.contracts import from_payload
from quantlab.contracts.generated.common_schema import Actor
from quantlab.contracts.generated.execution_request_schema import ExecutionRequest
from quantlab.contracts.generated.order_record_schema import OrderRecord
from quantlab.contracts.generated.position_snapshot_schema import PositionSnapshot
from quantlab.contracts.generated.risk_assessment_schema import Check, RiskAssessment
from quantlab.contracts.generated.strategy_approval_schema import StrategyApproval
from quantlab.contracts.generated.trading_permission_schema import TradingPermission
from quantlab.risk import MarketQuote, RiskContext, RiskLimits, RiskPolicy, evaluate

NOW = datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC)
BTC = "binance:usdm_perp:BTCUSDT"
MARK = Decimal("50000")
HUMAN = Actor(type="human", id="alice")
STRATEGY = {"strategy_id": "synthetic_trend", "strategy_version": "1.0.0"}


def instrument(symbol: str = "BTCUSDT", base: str = "BTC", quote: str = "USDT") -> dict[str, Any]:
    return {
        "symbol": symbol,
        "base_asset": base,
        "quote_asset": quote,
        "venue": "binance",
        "market_type": "usdm_perp",
    }


def key(symbol: str) -> str:
    return f"binance:usdm_perp:{symbol}"


def limits_doc(**overrides: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "quote_asset": "USDT",
        "allowed_modes": ["paper", "live"],
        "instruments": {
            BTC: {"tick_size": "0.10", "lot_size": "0.001", "min_qty": "0.001", "max_qty": "10"}
        },
        "max_position_notional_quote": "10000",
        "max_portfolio_exposure_quote": "20000",
        "max_leverage": "2",
        "max_daily_loss_quote": "500",
        "drawdown_reduce_only_fraction": "0.10",
        "drawdown_halt_fraction": "0.20",
        "max_open_positions": 3,
        "max_order_notional_quote": "5000",
        "max_price_deviation_fraction": "0.01",
        "require_stop_loss": True,
        "max_data_age_seconds": 30,
        "duplicate_window_seconds": 3600,
    }
    doc.update(overrides)
    return doc


def make_policy(version: int = 1, policy_id: str = "core", **overrides: Any) -> RiskPolicy:
    return RiskPolicy(
        policy_id=policy_id,
        version=version,
        limits=RiskLimits.from_json(limits_doc(**overrides)),
        created_by=HUMAN,
        created_at=NOW - timedelta(days=1),
    )


def prov(producer: str = "engine07.execution.test") -> dict[str, Any]:
    return provenance(producer, "1.0.0", created_at=NOW)


def make_request(**overrides: Any) -> ExecutionRequest:
    doc: dict[str, Any] = {
        "schema_version": "1.0.0",
        "request_id": "req_1",
        "signal_id": "sig_1",
        "strategy": dict(STRATEGY),
        "permission_id": "perm_1",
        "mode": "paper",
        "instrument": instrument(),
        "side": "buy",
        "order_type": "limit",
        "quantity": "0.05",
        "limit_price": "50000.0",
        "reduce_only": False,
        "idempotency_key": "cid_1",
        "risk_assessment_id": None,
        "created_at": to_iso_z(NOW),
        "provenance": prov(),
    }
    doc.update(overrides)
    return from_payload(ExecutionRequest, doc)


def make_permission(**overrides: Any) -> TradingPermission:
    doc: dict[str, Any] = {
        "schema_version": "1.0.0",
        "permission_id": "perm_1",
        "strategy": dict(STRATEGY),
        "mode": "paper",
        "instrument": instrument(),
        "granted_at": to_iso_z(NOW - timedelta(days=1)),
        "expires_at": to_iso_z(NOW + timedelta(days=30)),
        "risk_policy_id": "core",
        "risk_policy_version": 1,
        "max_position_notional_quote": 8000,
        "max_leverage": 2,
        "approval_id": "appr_1",
        "revoked": False,
        "revoked_at": None,
        "revoked_reason": None,
        "provenance": prov("engine06.validation.test"),
    }
    doc.update(overrides)
    return from_payload(TradingPermission, doc)


def make_approval(**overrides: Any) -> StrategyApproval:
    doc: dict[str, Any] = {
        "schema_version": "1.0.0",
        "approval_id": "appr_1",
        "strategy": dict(STRATEGY),
        "stage_from": "walk_forward_validation",
        "stage_to": "paper_trading",
        "decision": "approved",
        "validation_report_id": "vr_1",
        "approver": {"type": "human", "id": "alice"},
        "reason": "synthetic test approval",
        "decided_at": to_iso_z(NOW - timedelta(days=2)),
        "provenance": prov("engine06.validation.test"),
    }
    doc.update(overrides)
    return from_payload(StrategyApproval, doc)


def make_position(
    qty: str,
    symbol: str = "BTCUSDT",
    *,
    mode: str = "paper",
    age_s: float = 5,
    reconciled: bool = True,
    snapshot_id: str | None = None,
) -> PositionSnapshot:
    return from_payload(
        PositionSnapshot,
        {
            "schema_version": "1.0.0",
            "snapshot_id": snapshot_id or f"pos_{symbol}_{qty}",
            "mode": mode,
            "instrument": instrument(symbol, symbol.removesuffix("USDT")),
            "strategy": None,
            "quantity": qty,
            "avg_entry_price": None,
            "mark_price": None,
            "unrealized_pnl_quote": 0,
            "realized_pnl_quote": 0,
            "funding_paid_quote": 0,
            "as_of": to_iso_z(NOW - timedelta(seconds=age_s)),
            "reconciled": reconciled,
            "reconciliation_diff": None,
            "provenance": prov(),
        },
    )


def make_order(
    side: str,
    qty: str,
    *,
    filled: str = "0",
    symbol: str = "BTCUSDT",
    status: str = "submitted",
    client_order_id: str = "cid_open",
    mode: str = "paper",
) -> OrderRecord:
    return from_payload(
        OrderRecord,
        {
            "schema_version": "1.0.0",
            "order_id": f"ord_{client_order_id}",
            "client_order_id": client_order_id,
            "request_id": f"req_{client_order_id}",
            "exchange_order_id": None,
            "mode": mode,
            "instrument": instrument(symbol, symbol.removesuffix("USDT")),
            "side": side,
            "order_type": "limit",
            "quantity": qty,
            "limit_price": "50000.0",
            "status": status,
            "filled_quantity": filled,
            "avg_fill_price": None,
            "fills": [],
            "reject_reason": None,
            "submitted_at": to_iso_z(NOW),
            "updated_at": to_iso_z(NOW),
            "provenance": prov(),
        },
    )


def make_context(**overrides: Any) -> RiskContext:
    base = RiskContext(
        now=NOW,
        equity_quote=Decimal("10000"),
        peak_equity_quote=Decimal("10500"),
        day_pnl_quote=Decimal("-100"),
        day_pnl_utc_date=NOW.date(),
        positions=(),
        open_orders=(),
        recent_order_keys={},
        market={BTC: MarketQuote(MARK, NOW - timedelta(seconds=1))},
        exchange_connected=True,
        kill_switch_engaged=False,
        permission=make_permission(),
        approval=make_approval(),
        stop_loss_price=Decimal("49000"),
    )
    return dataclasses.replace(base, **overrides)


def quotes(**marks: str) -> Mapping[str, MarketQuote]:
    out = {BTC: MarketQuote(MARK, NOW - timedelta(seconds=1))}
    for sym, price in marks.items():
        out[key(sym)] = MarketQuote(Decimal(price), NOW - timedelta(seconds=1))
    return out


def settings(live: bool = False) -> Settings:
    return dataclasses.replace(load_settings(), live_trading_enabled=live)


def run(
    request: ExecutionRequest | None = None,
    context: RiskContext | None = None,
    policy: RiskPolicy | None = None,
    *,
    live: bool = False,
) -> RiskAssessment:
    return evaluate(
        request or make_request(),
        context or make_context(),
        policy or make_policy(),
        settings=settings(live),
    )


def check(assessment: RiskAssessment, name: str) -> Check:
    matches = [c for c in assessment.checks if c.check == name]
    assert len(matches) == 1, f"{name}: {[c.check for c in assessment.checks]}"
    return matches[0]


def failed(assessment: RiskAssessment) -> set[str]:
    return {c.check for c in assessment.checks if not c.passed}

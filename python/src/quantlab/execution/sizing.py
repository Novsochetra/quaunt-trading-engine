"""Position Sizer (portfolio manager for one paper/live account = one execution session).

Entry size = the backtest's rule, then capped by limits so that the risk guard *can* approve:

1. ``qty = round_down_lot(|target_exposure| * equity / mark)`` - identical to the Engine 05
   event-driven backtest (``target_exposure`` = signed fraction of equity from the strategy).
2. Caps (quote notional, divided by ``mark``): risk policy ``max_position_notional_quote``,
   ``max_order_notional_quote``, ``max_portfolio_exposure_quote``, ``max_leverage * equity`` and
   the permission's ``max_position_notional_quote`` / ``max_leverage * equity`` - each cap that
   binds is reported. A capped size makes paper differ from an uncapped backtest (reported).
3. Lot rounding toward zero to both the simulator's instrument spec and the policy's
   ``lot_size``; quantities below ``min_qty`` / min notional are skipped (never rounded up).

Exit size = the whole position (reduce-only). All arithmetic is ``Decimal``.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal

from quantlab.contracts.generated.trading_permission_schema import TradingPermission
from quantlab.risk import RiskPolicy
from quantlab.sim import InstrumentSpec, to_decimal

ZERO = Decimal(0)


@dataclass(frozen=True)
class SizeResult:
    quantity: Decimal
    notional_quote: Decimal
    raw_quantity: Decimal
    capped_by: tuple[str, ...]
    skipped_reason: str | None


def _floor_to(q: Decimal, step: Decimal) -> Decimal:
    return (q / step).to_integral_value(rounding=ROUND_DOWN) * step


def size_entry(  # noqa: PLR0917
    target_exposure: float,
    equity: Decimal,
    mark: Decimal,
    spec: InstrumentSpec,
    policy: RiskPolicy,
    permission: TradingPermission,
    instrument_key: str,
) -> SizeResult:
    if equity <= 0 or mark <= 0:
        return SizeResult(ZERO, ZERO, ZERO, (), "equity or mark price not positive")
    raw = to_decimal(abs(target_exposure)) * equity / mark
    qty = spec.round_qty(raw)
    lim = policy.limits
    caps = {
        "policy.max_position_notional_quote": lim.max_position_notional_quote,
        "policy.max_order_notional_quote": lim.max_order_notional_quote,
        "policy.max_portfolio_exposure_quote": lim.max_portfolio_exposure_quote,
        "policy.max_leverage": lim.max_leverage * equity,
        "permission.max_position_notional_quote": to_decimal(
            permission.max_position_notional_quote
        ),
        "permission.max_leverage": to_decimal(permission.max_leverage) * equity,
    }
    capped: list[str] = []
    for name, cap_quote in caps.items():
        if qty * mark > cap_quote:
            qty = spec.round_qty(cap_quote / mark)
            capped.append(name)
    inst = lim.instruments.get(instrument_key)
    if inst is None:
        return SizeResult(ZERO, ZERO, raw, tuple(capped), f"{instrument_key} not in risk policy")
    qty = _floor_to(qty, inst.lot_size)
    if qty > inst.max_qty:
        qty = _floor_to(inst.max_qty, inst.lot_size)
        capped.append("policy.instrument.max_qty")
    if qty < inst.min_qty or not spec.is_tradeable(qty, mark):
        return SizeResult(
            qty,
            qty * mark,
            raw,
            tuple(capped),
            "size below exchange/policy minimums after rounding",
        )
    return SizeResult(qty, qty * mark, raw, tuple(capped), None)


def stop_loss_price(
    side: str, mark: Decimal, stop_distance: Decimal | None, spec: InstrumentSpec
) -> Decimal | None:
    """Protective stop the venue will attach, estimated at the decision mark (tick-rounded).
    The venue places the real stop at ``fill -/+ stop_distance``."""
    if stop_distance is None or stop_distance <= 0:
        return None
    px = mark - stop_distance if side == "buy" else mark + stop_distance
    px = spec.round_price(px)
    return px if px > 0 else None

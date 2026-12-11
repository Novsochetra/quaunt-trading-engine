"""Deterministic pre-trade risk guard: ``evaluate(request, context, policy) -> RiskAssessment``.

Properties (tested):

* Pure: the only inputs are the arguments (and ``settings.live_trading_enabled``); it never
  reads the clock (``context.now``), the database, the network or any AI component.
* Fail closed: every check is always evaluated and recorded; any missing, stale, inconsistent
  or unparsable input fails the checks that need it, and any unexpected exception becomes a
  failed check. The decision is ``approve`` only if every check passed.
* Exposure is projected worst-case: per instrument ``max(|q + open_buys|, |q - open_sells|)``
  including the new order, valued at the context mark price.
* Exposure-reducing orders (``reduce_only`` and strictly shrinking an existing position without
  flipping it, after accounting for other working orders on the same side) remain allowed while
  the kill switch is engaged or loss/drawdown limits are breached, so positions can always be
  closed. They are still subject to permission, connectivity, freshness, duplicate and order
  validity checks.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from quantlab.common.config import Settings, load_settings
from quantlab.common.hashing import deterministic_id, sha256_json
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import ensure_utc, to_iso_z
from quantlab.contracts.generated.execution_request_schema import ExecutionRequest
from quantlab.contracts.generated.risk_assessment_schema import Check, RiskAssessment
from quantlab.contracts.generated.strategy_approval_schema import StrategyApproval
from quantlab.contracts.generated.trading_permission_schema import TradingPermission
from quantlab.risk.context import RiskContext
from quantlab.risk.policy import RiskPolicy, instrument_key

PRODUCER = "engine06.risk.guard"
PRODUCER_VERSION = "1.0.0"
OPEN_ORDER_STATUSES = frozenset({"new", "submitted", "partially_filled"})
# Strategy stages whose approval may back a permission, per trading mode.
PAPER_APPROVAL_STAGES = frozenset({"paper_trading", "human_approval", "controlled_live_eligible"})
LIVE_APPROVAL_STAGES = frozenset({"controlled_live_eligible"})

Scalar = float | str | bool | None


class RiskInputError(ValueError):
    """A required input is missing, stale, inconsistent or malformed (=> fail closed)."""


def _fmt(d: Decimal | None) -> str | None:
    return None if d is None else format(d, "f")


def _check(name: str, passed: bool, limit: Scalar, observed: Scalar, message: str) -> Check:
    return Check(check=name, passed=passed, limit=limit, observed=observed, message=message)


def _parse_dec(raw: str | None, what: str) -> Decimal:
    if raw is None:
        raise RiskInputError(f"{what} missing")
    try:
        value = Decimal(raw)
    except InvalidOperation:
        raise RiskInputError(f"{what} is not a decimal: {raw!r}") from None
    if not value.is_finite():
        raise RiskInputError(f"{what} is not finite")
    return value


def request_instrument_key(request: ExecutionRequest) -> str:
    i = request.instrument
    return instrument_key(i.venue, i.market_type, i.symbol)


def order_quantity(request: ExecutionRequest) -> Decimal:
    qty = _parse_dec(request.quantity, "quantity")
    if qty <= 0:
        raise RiskInputError(f"quantity must be > 0, got {request.quantity}")
    return qty


def limit_price(request: ExecutionRequest) -> Decimal | None:
    return None if request.limit_price is None else _parse_dec(request.limit_price.root, "price")


@dataclass(frozen=True)
class ExposureProjection:
    """Worst-case exposure before/after the order (quantities base units, notionals quote)."""

    instrument: str
    position_qty: Decimal
    order_signed_qty: Decimal
    worst_abs_qty_before: Decimal
    worst_abs_qty_after: Decimal
    mark_price: Decimal
    position_notional_after: Decimal
    gross_exposure_before: Decimal
    gross_exposure_after: Decimal
    open_positions_before: int
    open_positions_after: int
    exposure_reducing: bool
    instruments_valued: tuple[str, ...]


def project_exposure(request: ExecutionRequest, context: RiskContext) -> ExposureProjection:
    """Project worst-case exposure including working orders. Raises :class:`RiskInputError`."""
    if context.positions is None:
        raise RiskInputError("positions unknown")
    if context.open_orders is None:
        raise RiskInputError("open orders unknown")
    key = request_instrument_key(request)
    qty = order_quantity(request)
    signed = qty if request.side == "buy" else -qty

    net: dict[str, Decimal] = {}
    for p in context.positions:
        if p.mode != request.mode:
            raise RiskInputError(f"position {p.snapshot_id} is {p.mode}, request is {request.mode}")
        k = instrument_key(p.instrument.venue, p.instrument.market_type, p.instrument.symbol)
        net[k] = net.get(k, Decimal(0)) + _parse_dec(p.quantity, f"position {p.snapshot_id} qty")
    buys: dict[str, Decimal] = {}
    sells: dict[str, Decimal] = {}
    for o in context.open_orders:
        if o.status not in OPEN_ORDER_STATUSES:
            continue
        if o.mode != request.mode:
            raise RiskInputError(f"open order {o.order_id} is {o.mode}, request is {request.mode}")
        remaining = _parse_dec(o.quantity, "order qty") - _parse_dec(o.filled_quantity, "filled")
        if remaining < 0:
            raise RiskInputError(f"open order {o.order_id} filled more than its quantity")
        k = instrument_key(o.instrument.venue, o.instrument.market_type, o.instrument.symbol)
        book = buys if o.side == "buy" else sells
        book[k] = book.get(k, Decimal(0)) + remaining

    def worst(q: Decimal, b: Decimal, s: Decimal) -> Decimal:
        return max(abs(q + b), abs(q - s))

    zero = Decimal(0)
    keys = {
        k for k in set(net) | set(buys) | set(sells) if net.get(k) or buys.get(k) or sells.get(k)
    }
    keys.add(key)
    marks: dict[str, Decimal] = {}
    for k in sorted(keys):
        quote = context.market.get(k)
        if quote is None:
            raise RiskInputError(f"no mark price for {k}")
        if not quote.mark_price.is_finite() or quote.mark_price <= 0:
            raise RiskInputError(f"invalid mark price for {k}: {quote.mark_price}")
        marks[k] = quote.mark_price

    q, b, s = net.get(key, zero), buys.get(key, zero), sells.get(key, zero)
    before = {k: worst(net.get(k, zero), buys.get(k, zero), sells.get(k, zero)) for k in keys}
    after_req = worst(q, b + qty, s) if request.side == "buy" else worst(q, b, s + qty)
    gross_before = sum((before[k] * marks[k] for k in keys), zero)
    gross_after = gross_before - before[key] * marks[key] + after_req * marks[key]
    opened_before = {k for k in keys if before[k] != 0}
    opened_after = {k for k in opened_before if k != key} | ({key} if after_req != 0 else set())

    same_side_open = s if request.side == "sell" else b
    reducing = (
        request.reduce_only
        and q != 0
        and (q > 0) != (signed > 0)
        and qty + same_side_open <= abs(q)
    )
    return ExposureProjection(
        instrument=key,
        position_qty=q,
        order_signed_qty=signed,
        worst_abs_qty_before=before[key],
        worst_abs_qty_after=after_req,
        mark_price=marks[key],
        position_notional_after=after_req * marks[key],
        gross_exposure_before=gross_before,
        gross_exposure_after=gross_after,
        open_positions_before=len(opened_before),
        open_positions_after=len(opened_after),
        exposure_reducing=reducing,
        instruments_valued=tuple(sorted(keys)),
    )


def is_exposure_reducing(request: ExecutionRequest, context: RiskContext) -> bool:
    """True only if the order provably reduces exposure (unknown inputs => False)."""
    try:
        return project_exposure(request, context).exposure_reducing
    except Exception:  # unknown => not provably reducing
        return False


# --------------------------------------------------------------------------- permission checks

_PERMISSION_CHECKS = (
    "permission_present",
    "permission_id_match",
    "permission_strategy_match",
    "permission_mode_match",
    "permission_instrument_match",
    "permission_not_revoked",
    "permission_validity_window",
    "permission_policy_match",
    "strategy_approval_valid",
    "live_requires_human_approval",
    "live_trading_enabled",
)


def check_permission(
    request: ExecutionRequest,
    permission: TradingPermission | None,
    approval: StrategyApproval | None,
    policy: RiskPolicy,
    *,
    now: datetime,
    live_trading_enabled: bool,
    exposure_reducing: bool = False,
) -> list[Check]:
    """Permission checks (exact strategy version, mode, instrument, validity, policy, approval).

    Wind-down: a permission that was valid when granted but is now revoked or expired still
    allows *exposure-reducing* orders (``exposure_reducing=True``), so a paused/retired strategy
    can always close its positions. Every other check (exact version, mode, instrument, policy,
    approval, live flag) still applies.

    ``live`` additionally requires the global ``live_trading_enabled`` flag AND a strategy
    approval to ``controlled_live_eligible`` decided by a human. ``now`` is the evaluation time.
    """
    now = ensure_utc(now)
    live = request.mode == "live"
    out: list[Check] = []

    live_flag = _check(
        "live_trading_enabled",
        live_trading_enabled or not live,
        True if live else None,
        live_trading_enabled,
        (
            "live trading enabled by global setting"
            if live_trading_enabled
            else "live trading disabled by global setting QUANTLAB_LIVE_TRADING_ENABLED"
        )
        if live
        else "paper mode: global live flag not required",
    )
    if permission is None:
        out.extend(
            _check(name, False, None, None, "fail-closed: no trading permission supplied")
            for name in _PERMISSION_CHECKS[:-1]
        )
        out.append(live_flag)
        return out

    p = permission
    out.append(_check("permission_present", True, None, p.permission_id, "permission supplied"))
    out.append(
        _check(
            "permission_id_match",
            p.permission_id == request.permission_id,
            request.permission_id,
            p.permission_id,
            "request must reference the supplied permission",
        )
    )
    req_s = f"{request.strategy.strategy_id}@{request.strategy.strategy_version}"
    perm_s = f"{p.strategy.strategy_id}@{p.strategy.strategy_version}"
    out.append(
        _check(
            "permission_strategy_match",
            req_s == perm_s,
            perm_s,
            req_s,
            "exact strategy id and version must match the permission",
        )
    )
    out.append(
        _check(
            "permission_mode_match",
            p.mode == request.mode,
            p.mode,
            request.mode,
            "request mode must equal permission mode",
        )
    )
    perm_i = instrument_key(p.instrument.venue, p.instrument.market_type, p.instrument.symbol)
    out.append(
        _check(
            "permission_instrument_match",
            p.instrument == request.instrument,
            perm_i,
            request_instrument_key(request),
            "instrument (incl. base/quote assets) must equal the permission's",
        )
    )
    revoked = p.revoked or p.revoked_at is not None
    wind_down = exposure_reducing and p.granted_at <= now
    out.append(
        _check(
            "permission_not_revoked",
            not revoked or wind_down,
            False,
            revoked,
            (f"permission revoked: {p.revoked_reason}" if revoked else "permission not revoked")
            + ("; exposure-reducing wind-down allowed" if revoked and wind_down else ""),
        )
    )
    in_window = p.granted_at <= now and (p.expires_at is None or now < p.expires_at)
    out.append(
        _check(
            "permission_validity_window",
            in_window or wind_down,
            None if p.expires_at is None else to_iso_z(p.expires_at),
            to_iso_z(now),
            f"valid from {to_iso_z(p.granted_at)} until "
            f"{'no expiry' if p.expires_at is None else to_iso_z(p.expires_at)} (exclusive)"
            + (
                "; expired - exposure-reducing wind-down allowed"
                if not in_window and wind_down
                else ""
            ),
        )
    )
    want = f"{policy.policy_id}@{policy.version}"
    got = f"{p.risk_policy_id}@{p.risk_policy_version}"
    out.append(
        _check(
            "permission_policy_match",
            want == got,
            got,
            want,
            "evaluated policy id/version must be the one named in the permission",
        )
    )

    problems: list[str] = []
    if approval is None:
        problems.append("no strategy approval supplied")
    else:
        a = approval
        allowed_stages = LIVE_APPROVAL_STAGES if live else PAPER_APPROVAL_STAGES
        allowed_approvers = {"human"} if live else {"human", "system"}
        if a.approval_id != p.approval_id:
            problems.append(f"approval id {a.approval_id} != permission's {p.approval_id}")
        if a.strategy != p.strategy:
            problems.append("approval is for a different strategy version")
        if a.decision != "approved":
            problems.append(f"approval decision is {a.decision}")
        if a.approver.type not in allowed_approvers:
            problems.append(f"approver type {a.approver.type} not allowed for {request.mode}")
        if a.stage_to not in allowed_stages:
            problems.append(f"approved stage {a.stage_to} does not allow {request.mode}")
        if a.decided_at > now:
            problems.append("approval decided in the future")
    out.append(
        _check(
            "strategy_approval_valid",
            not problems,
            p.approval_id,
            None if approval is None else approval.approval_id,
            "; ".join(problems) or "approval matches permission and allows this mode",
        )
    )
    if live:
        human_live = (
            approval is not None
            and approval.approval_id == p.approval_id
            and approval.decision == "approved"
            and approval.approver.type == "human"
            and approval.stage_to == "controlled_live_eligible"
        )
        out.append(
            _check(
                "live_requires_human_approval",
                human_live,
                "human",
                None if approval is None else approval.approver.type,
                "live requires a human approval to controlled_live_eligible",
            )
        )
    else:
        out.append(
            _check("live_requires_human_approval", True, None, None, "paper mode: not applicable")
        )
    out.append(live_flag)
    return out


# --------------------------------------------------------------------------- guard


class _Facts:
    """Lazily computed shared inputs; errors are kept and reported by dependent checks."""

    def __init__(self, request: ExecutionRequest, context: RiskContext, policy: RiskPolicy):
        self.key = request_instrument_key(request)
        self.inst = policy.limits.instruments.get(self.key)
        self.projection: ExposureProjection | None = None
        self.projection_error: str | None = None
        try:
            self.projection = project_exposure(request, context)
        except Exception as exc:  # fail closed: dependent checks report the error
            self.projection_error = f"{type(exc).__name__}: {exc}"

    @property
    def reducing(self) -> bool:
        return self.projection is not None and self.projection.exposure_reducing

    def proj(self) -> ExposureProjection:
        if self.projection is None:
            raise RiskInputError(f"exposure projection unavailable: {self.projection_error}")
        return self.projection


def _guarded(name: str, fn: Callable[[], Check]) -> Check:
    try:
        return fn()
    except Exception as exc:  # fail closed: any error fails this check
        return _check(name, False, None, None, f"fail-closed: {exc}")


def _run_checks(
    request: ExecutionRequest, ctx: RiskContext, policy: RiskPolicy, live_enabled: bool
) -> list[Check]:
    lim = policy.limits
    facts = _Facts(request, ctx, policy)
    now = ctx.now
    checks: list[Check] = []

    checks.append(
        _check(
            "mode_allowed",
            request.mode in lim.allowed_modes,
            ",".join(sorted(lim.allowed_modes)),
            request.mode,
            "trading mode must be allowed by the policy",
        )
    )
    quote_ok = request.instrument.quote_asset == lim.quote_asset
    checks.append(
        _check(
            "instrument_allowed",
            facts.inst is not None and quote_ok,
            ",".join(sorted(lim.instruments)),
            facts.key,
            "instrument must be listed in the policy and quoted in "
            f"{lim.quote_asset} (got {request.instrument.quote_asset})",
        )
    )
    checks.extend(
        check_permission(
            request,
            ctx.permission,
            ctx.approval,
            policy,
            now=now,
            live_trading_enabled=live_enabled,
            exposure_reducing=facts.reducing,
        )
    )

    def kill_switch() -> Check:
        engaged = ctx.kill_switch_engaged
        state = "unknown (treated as engaged)" if engaged is None else str(engaged).lower()
        effective = engaged is None or engaged
        if not effective:
            return _check("kill_switch", True, False, False, "kill switch disengaged")
        return _check(
            "kill_switch",
            facts.reducing,
            False,
            True if engaged is None else engaged,
            f"kill switch {state}: "
            + ("exposure-reducing order allowed" if facts.reducing else "order blocked"),
        )

    def connection() -> Check:
        c = ctx.exchange_connected
        return _check(
            "exchange_connection",
            c is True,
            True,
            c,
            "exchange connection healthy" if c else "exchange connection not healthy/unknown",
        )

    def market_freshness() -> Check:
        keys = facts.proj().instruments_valued
        worst_age = Decimal(0)
        for k in keys:
            q = ctx.market[k]
            age = Decimal(str((now - q.as_of) / timedelta(microseconds=1))) / Decimal(1_000_000)
            if age < 0:
                raise RiskInputError(f"market data for {k} is timestamped in the future")
            worst_age = max(worst_age, age)
        return _check(
            "market_data_freshness",
            worst_age <= lim.max_data_age_seconds,
            lim.max_data_age_seconds,
            float(worst_age),
            f"oldest mark price used is {worst_age}s old ({', '.join(keys)})",
        )

    def position_freshness() -> Check:
        if ctx.positions is None:
            raise RiskInputError("positions unknown")
        worst_age = Decimal(0)
        for p in ctx.positions:
            if p.mode != request.mode:
                raise RiskInputError(f"position {p.snapshot_id} mode {p.mode} != {request.mode}")
            if not p.reconciled:
                raise RiskInputError(f"position {p.snapshot_id} not reconciled")
            age = Decimal(str((now - p.as_of) / timedelta(microseconds=1))) / Decimal(1_000_000)
            if age < 0:
                raise RiskInputError(f"position {p.snapshot_id} timestamped in the future")
            worst_age = max(worst_age, age)
        return _check(
            "position_data_freshness",
            worst_age <= lim.max_data_age_seconds,
            lim.max_data_age_seconds,
            float(worst_age),
            f"{len(ctx.positions)} reconciled position snapshot(s), oldest {worst_age}s",
        )

    def duplicate() -> Check:
        if ctx.recent_order_keys is None:
            raise RiskInputError("recent order keys unknown")
        if ctx.open_orders is None:
            raise RiskInputError("open orders unknown")
        key = request.idempotency_key
        cutoff = now - timedelta(seconds=lim.duplicate_window_seconds)
        seen = ctx.recent_order_keys.get(key)
        dup_recent = seen is not None and seen >= cutoff
        dup_open = any(o.client_order_id == key for o in ctx.open_orders)
        return _check(
            "duplicate_order",
            not (dup_recent or dup_open),
            lim.duplicate_window_seconds,
            dup_recent or dup_open,
            f"idempotency key {key!r} "
            + (
                "already used within window"
                if dup_recent
                else "matches a working order"
                if dup_open
                else "not seen"
            ),
        )

    def qty_valid() -> Check:
        qty = order_quantity(request)
        return _check("order_quantity_positive", True, "0", _fmt(qty), "quantity > 0")

    def qty_bounds() -> Check:
        qty = order_quantity(request)
        if facts.inst is None:
            raise RiskInputError(f"no instrument limits for {facts.key}")
        return _check(
            "order_quantity_bounds",
            facts.inst.min_qty <= qty <= facts.inst.max_qty,
            f"{_fmt(facts.inst.min_qty)}..{_fmt(facts.inst.max_qty)}",
            _fmt(qty),
            "min_qty <= quantity <= max_qty (base units)",
        )

    def lot() -> Check:
        qty = order_quantity(request)
        if facts.inst is None:
            raise RiskInputError(f"no instrument limits for {facts.key}")
        rem = qty % facts.inst.lot_size
        return _check(
            "order_lot_size",
            rem == 0,
            _fmt(facts.inst.lot_size),
            _fmt(qty),
            "quantity must be a multiple of lot_size" + ("" if rem == 0 else f" (rem {rem})"),
        )

    def price_fields() -> Check:
        price = limit_price(request)
        if request.order_type == "limit":
            ok = price is not None and price > 0
            msg = "limit order requires a positive limit_price"
        else:
            ok = price is None
            msg = "market order must not carry a limit_price"
        return _check("order_price_fields", ok, request.order_type, _fmt(price), msg)

    def tick() -> Check:
        if request.order_type == "market":
            return _check("order_tick_size", True, None, None, "market order: not applicable")
        price = limit_price(request)
        if price is None or price <= 0:
            raise RiskInputError("limit price missing or non-positive")
        if facts.inst is None:
            raise RiskInputError(f"no instrument limits for {facts.key}")
        rem = price % facts.inst.tick_size
        return _check(
            "order_tick_size",
            rem == 0,
            _fmt(facts.inst.tick_size),
            _fmt(price),
            "limit price must be a multiple of tick_size",
        )

    def price_band() -> Check:
        if request.order_type == "market":
            return _check("price_band", True, None, None, "market order: not applicable")
        price = limit_price(request)
        if price is None or price <= 0:
            raise RiskInputError("limit price missing or non-positive")
        mark = facts.proj().mark_price
        dev = abs(price - mark) / mark
        return _check(
            "price_band",
            dev <= lim.max_price_deviation_fraction,
            _fmt(lim.max_price_deviation_fraction),
            _fmt(dev),
            f"|limit - mark| / mark (mark {_fmt(mark)})",
        )

    def reduce_only() -> Check:
        if not request.reduce_only:
            return _check("reduce_only_consistency", True, None, False, "not reduce-only")
        proj = facts.proj()
        return _check(
            "reduce_only_consistency",
            proj.exposure_reducing,
            True,
            proj.exposure_reducing,
            "reduce-only order must shrink an existing position without flipping it "
            f"(position {_fmt(proj.position_qty)}, order {_fmt(proj.order_signed_qty)})",
        )

    def order_notional() -> Check:
        qty = order_quantity(request)
        price = limit_price(request) if request.order_type == "limit" else facts.proj().mark_price
        if price is None:
            raise RiskInputError("no price to value the order")
        notional = qty * price
        return _check(
            "max_order_notional",
            notional <= lim.max_order_notional_quote,
            _fmt(lim.max_order_notional_quote),
            _fmt(notional),
            f"order notional in {lim.quote_asset}",
        )

    def _cap(policy_value: Decimal, permission_value: float | None) -> Decimal:
        if permission_value is None:
            return policy_value
        return min(policy_value, Decimal(str(permission_value)))

    def position_notional() -> Check:
        proj = facts.proj()
        limit = _cap(
            lim.max_position_notional_quote,
            None if ctx.permission is None else ctx.permission.max_position_notional_quote,
        )
        ok = proj.position_notional_after <= limit or proj.exposure_reducing
        return _check(
            "max_position_notional",
            ok,
            _fmt(limit),
            _fmt(proj.position_notional_after),
            f"worst-case |position| x mark after order in {lim.quote_asset} "
            "(min of policy and permission limits)"
            + ("; exposure-reducing" if proj.exposure_reducing else ""),
        )

    def portfolio() -> Check:
        proj = facts.proj()
        ok = proj.gross_exposure_after <= lim.max_portfolio_exposure_quote or proj.exposure_reducing
        return _check(
            "max_portfolio_exposure",
            ok,
            _fmt(lim.max_portfolio_exposure_quote),
            _fmt(proj.gross_exposure_after),
            f"gross worst-case exposure after order in {lim.quote_asset}",
        )

    def leverage() -> Check:
        proj = facts.proj()
        equity = ctx.equity_quote
        if equity is None or not equity.is_finite() or equity <= 0:
            raise RiskInputError(f"equity unknown or non-positive: {equity}")
        lev = proj.gross_exposure_after / equity
        limit = _cap(
            lim.max_leverage, None if ctx.permission is None else ctx.permission.max_leverage
        )
        return _check(
            "max_leverage",
            lev <= limit or proj.exposure_reducing,
            _fmt(limit),
            _fmt(lev),
            "gross exposure after order / equity (min of policy and permission limits)",
        )

    def open_positions() -> Check:
        proj = facts.proj()
        return _check(
            "max_open_positions",
            proj.open_positions_after <= lim.max_open_positions or proj.exposure_reducing,
            float(lim.max_open_positions),
            float(proj.open_positions_after),
            "instruments with a position or working order after this order",
        )

    def daily_loss() -> Check:
        pnl, day = ctx.day_pnl_quote, ctx.day_pnl_utc_date
        if pnl is None or day is None or not pnl.is_finite():
            raise RiskInputError("day PnL unknown")
        if day != now.date():
            raise RiskInputError(f"day PnL is for {day}, evaluation UTC day is {now.date()}")
        loss = max(Decimal(0), -pnl)
        within = loss <= lim.max_daily_loss_quote
        return _check(
            "max_daily_loss",
            within or facts.reducing,
            _fmt(lim.max_daily_loss_quote),
            _fmt(loss),
            f"realized+unrealized loss since 00:00 UTC in {lim.quote_asset}"
            + ("" if within else "; breached - only exposure-reducing orders allowed"),
        )

    def drawdown_fraction() -> Decimal:
        eq, peak = ctx.equity_quote, ctx.peak_equity_quote
        if eq is None or peak is None or not eq.is_finite() or not peak.is_finite():
            raise RiskInputError("equity or peak equity unknown")
        if eq <= 0 or peak <= 0 or peak < eq:
            raise RiskInputError(f"inconsistent equity {eq} / peak {peak}")
        return (peak - eq) / peak

    def dd_check(name: str, threshold: Decimal, stage: str) -> Callable[[], Check]:
        def run() -> Check:
            dd = drawdown_fraction()
            within = dd <= threshold
            return _check(
                name,
                within or facts.reducing,
                _fmt(threshold),
                _fmt(dd),
                f"drawdown from peak equity; above threshold => {stage}"
                + ("" if within else " (breached; only exposure-reducing orders allowed)"),
            )

        return run

    def stop_loss() -> Check:
        if not lim.require_stop_loss:
            return _check("stop_loss", True, False, None, "policy does not require a stop-loss")
        if facts.reducing:
            return _check("stop_loss", True, True, None, "exposure-reducing order: not required")
        stop = ctx.stop_loss_price
        if stop is None or not stop.is_finite() or stop <= 0:
            return _check("stop_loss", False, True, None, "policy requires a protective stop")
        entry = limit_price(request) if request.order_type == "limit" else facts.proj().mark_price
        if entry is None:
            raise RiskInputError("no entry price")
        ok = stop < entry if request.side == "buy" else stop > entry
        return _check(
            "stop_loss",
            ok,
            True,
            _fmt(stop),
            f"stop must be {'below' if request.side == 'buy' else 'above'} entry {_fmt(entry)}",
        )

    named: list[tuple[str, Callable[[], Check]]] = [
        ("kill_switch", kill_switch),
        ("exchange_connection", connection),
        ("market_data_freshness", market_freshness),
        ("position_data_freshness", position_freshness),
        ("duplicate_order", duplicate),
        ("order_quantity_positive", qty_valid),
        ("order_quantity_bounds", qty_bounds),
        ("order_lot_size", lot),
        ("order_price_fields", price_fields),
        ("order_tick_size", tick),
        ("price_band", price_band),
        ("reduce_only_consistency", reduce_only),
        ("max_order_notional", order_notional),
        ("max_position_notional", position_notional),
        ("max_portfolio_exposure", portfolio),
        ("max_leverage", leverage),
        ("max_open_positions", open_positions),
        ("max_daily_loss", daily_loss),
        (
            "drawdown_reduce_only",
            dd_check("drawdown_reduce_only", lim.drawdown_reduce_only_fraction, "reduce-only"),
        ),
        ("drawdown_halt", dd_check("drawdown_halt", lim.drawdown_halt_fraction, "halt")),
        ("stop_loss", stop_loss),
    ]
    checks.extend(_guarded(name, fn) for name, fn in named)
    return checks


CHECK_NAMES: tuple[str, ...] = (
    "mode_allowed",
    "instrument_allowed",
    *_PERMISSION_CHECKS,
    "kill_switch",
    "exchange_connection",
    "market_data_freshness",
    "position_data_freshness",
    "duplicate_order",
    "order_quantity_positive",
    "order_quantity_bounds",
    "order_lot_size",
    "order_price_fields",
    "order_tick_size",
    "price_band",
    "reduce_only_consistency",
    "max_order_notional",
    "max_position_notional",
    "max_portfolio_exposure",
    "max_leverage",
    "max_open_positions",
    "max_daily_loss",
    "drawdown_reduce_only",
    "drawdown_halt",
    "stop_loss",
)


def evaluate(
    request: ExecutionRequest,
    context: RiskContext,
    policy: RiskPolicy,
    *,
    settings: Settings | None = None,
) -> RiskAssessment:
    """Evaluate one execution request. Deterministic for identical inputs; never raises for
    bad inputs (they produce failed checks and a ``reject``).

    ``settings`` supplies the global ``live_trading_enabled`` flag (default: environment via
    :func:`quantlab.common.config.load_settings`; live is disabled unless explicitly enabled).
    """
    live_enabled = (settings if settings is not None else load_settings()).live_trading_enabled
    try:
        checks = _run_checks(request, context, policy, live_enabled is True)
    except Exception as exc:  # fail closed on anything unexpected
        checks = [
            _check(
                "evaluation_error",
                False,
                None,
                None,
                f"fail-closed: {type(exc).__name__}: {exc}",
            )
        ]
    decision = "approve" if checks and all(c.passed for c in checks) else "reject"
    checks_hash = sha256_json([c.model_dump(mode="json") for c in checks])
    assessment_id = deterministic_id(
        "risk",
        request.request_id,
        policy.policy_id,
        policy.version,
        policy.limits_hash,
        to_iso_z(context.now),
        checks_hash,
    )
    return RiskAssessment.model_validate(
        {
            "assessment_id": assessment_id,
            "subject_type": "execution_request",
            "subject_id": request.request_id,
            "policy_id": policy.policy_id,
            "policy_version": policy.version,
            "decision": decision,
            "checks": [c.model_dump(mode="json") for c in checks],
            "evaluated_at": to_iso_z(context.now),
            "evaluator": "deterministic",
            "provenance": provenance(
                PRODUCER,
                PRODUCER_VERSION,
                sources=[
                    {"kind": "contract", "ref": f"ExecutionRequest:{request.request_id}"},
                    {"kind": "contract", "ref": f"TradingPermission:{request.permission_id}"},
                    {
                        "kind": "other",
                        "ref": f"risk_policy:{policy.policy_id}@{policy.version}",
                        "content_hash": policy.limits_hash,
                    },
                ],
                created_at=context.now,
            ),
        }
    )


def failed_checks(assessment: RiskAssessment) -> list[str]:
    return [c.check for c in assessment.checks if not c.passed]

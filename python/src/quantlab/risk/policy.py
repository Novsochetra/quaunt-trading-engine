"""Versioned, immutable risk policies (pure model + strict parsing; persistence in ``store``).

Units (all money/quantity math uses :class:`decimal.Decimal`, never float):

* ``*_quote``     amounts in the policy's quote asset (e.g. USDT): notional, equity, PnL.
* quantities      base-asset units (e.g. BTC); prices are quote per one base unit.
* ``*_fraction``  dimensionless ratios (``0.10`` = 10 %).
* ``*_seconds``   wall-clock seconds.
* ``max_leverage`` gross exposure / equity (dimensionless).

Limit semantics are uniform: a ``max_*`` limit (and every drawdown threshold) is respected when
``observed <= limit``; equality passes, anything above is a breach.

Decimal limits must be given as JSON strings (or integers) - floats are rejected so a policy file
can never introduce binary rounding. Unknown or missing keys are rejected.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from quantlab.common.hashing import sha256_json
from quantlab.common.timeutils import ensure_utc, parse_utc, to_iso_z
from quantlab.contracts.generated.common_schema import Actor

POLICY_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,99}$")
MODES = frozenset({"paper", "live"})


class PolicyValidationError(ValueError):
    """A policy limits document is malformed or inconsistent."""


def instrument_key(venue: str, market_type: str, symbol: str) -> str:
    """Instrument identifier used in policies and contexts (same as ``instruments.instrument_id``)."""
    return f"{venue}:{market_type}:{symbol}"


def _dec(raw: Any, name: str, *, positive: bool = True, allow_zero: bool = False) -> Decimal:
    if isinstance(raw, bool) or not isinstance(raw, str | int):
        raise PolicyValidationError(f"{name}: expected decimal string or integer, got {raw!r}")
    try:
        value = Decimal(raw) if isinstance(raw, int) else Decimal(raw.strip())
    except InvalidOperation:
        raise PolicyValidationError(f"{name}: invalid decimal {raw!r}") from None
    if not value.is_finite():
        raise PolicyValidationError(f"{name}: must be finite")
    if positive and (value < 0 or (value == 0 and not allow_zero)):
        raise PolicyValidationError(f"{name}: must be {'>= 0' if allow_zero else '> 0'}")
    return value


def _int(raw: Any, name: str, *, minimum: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise PolicyValidationError(f"{name}: expected integer, got {raw!r}")
    if raw < minimum:
        raise PolicyValidationError(f"{name}: must be >= {minimum}")
    return raw


def _bool(raw: Any, name: str) -> bool:
    if not isinstance(raw, bool):
        raise PolicyValidationError(f"{name}: expected boolean, got {raw!r}")
    return raw


def _exact_keys(doc: Mapping[str, Any], keys: set[str], where: str) -> None:
    missing = keys - set(doc)
    unknown = set(doc) - keys
    if missing or unknown:
        raise PolicyValidationError(
            f"{where}: missing keys {sorted(missing)}, unknown keys {sorted(unknown)}"
        )


def _fmt(d: Decimal) -> str:
    return format(d, "f")


@dataclass(frozen=True)
class InstrumentLimits:
    """Exchange-style order filters for one instrument (base-asset quantities, quote prices)."""

    tick_size: Decimal
    lot_size: Decimal
    min_qty: Decimal
    max_qty: Decimal

    @classmethod
    def from_json(cls, doc: Mapping[str, Any], where: str) -> InstrumentLimits:
        _exact_keys(doc, {"tick_size", "lot_size", "min_qty", "max_qty"}, where)
        out = cls(
            tick_size=_dec(doc["tick_size"], f"{where}.tick_size"),
            lot_size=_dec(doc["lot_size"], f"{where}.lot_size"),
            min_qty=_dec(doc["min_qty"], f"{where}.min_qty"),
            max_qty=_dec(doc["max_qty"], f"{where}.max_qty"),
        )
        if out.min_qty > out.max_qty:
            raise PolicyValidationError(f"{where}: min_qty > max_qty")
        return out

    def to_json(self) -> dict[str, str]:
        return {
            "tick_size": _fmt(self.tick_size),
            "lot_size": _fmt(self.lot_size),
            "min_qty": _fmt(self.min_qty),
            "max_qty": _fmt(self.max_qty),
        }


@dataclass(frozen=True)
class RiskLimits:
    """All limits of one policy version. See module docstring for units and semantics."""

    quote_asset: str
    allowed_modes: frozenset[str]
    instruments: Mapping[str, InstrumentLimits]
    max_position_notional_quote: Decimal
    max_portfolio_exposure_quote: Decimal
    max_leverage: Decimal
    max_daily_loss_quote: Decimal
    drawdown_reduce_only_fraction: Decimal
    drawdown_halt_fraction: Decimal
    max_open_positions: int
    max_order_notional_quote: Decimal
    max_price_deviation_fraction: Decimal
    require_stop_loss: bool
    max_data_age_seconds: int
    duplicate_window_seconds: int

    KEYS = frozenset(
        {
            "quote_asset",
            "allowed_modes",
            "instruments",
            "max_position_notional_quote",
            "max_portfolio_exposure_quote",
            "max_leverage",
            "max_daily_loss_quote",
            "drawdown_reduce_only_fraction",
            "drawdown_halt_fraction",
            "max_open_positions",
            "max_order_notional_quote",
            "max_price_deviation_fraction",
            "require_stop_loss",
            "max_data_age_seconds",
            "duplicate_window_seconds",
        }
    )

    @classmethod
    def from_json(cls, doc: Mapping[str, Any]) -> RiskLimits:
        if not isinstance(doc, Mapping):
            raise PolicyValidationError("limits: expected an object")
        _exact_keys(doc, set(cls.KEYS), "limits")
        quote = doc["quote_asset"]
        if not isinstance(quote, str) or not re.fullmatch(r"[A-Z0-9]{2,20}", quote):
            raise PolicyValidationError(f"quote_asset: invalid {quote!r}")
        modes = doc["allowed_modes"]
        if (
            not isinstance(modes, list)
            or not modes
            or not all(isinstance(m, str) for m in modes)
            or not set(modes) <= MODES
        ):
            raise PolicyValidationError(f"allowed_modes: non-empty subset of {sorted(MODES)}")
        instruments_raw = doc["instruments"]
        if not isinstance(instruments_raw, Mapping) or not instruments_raw:
            raise PolicyValidationError("instruments: non-empty object required")
        instruments: dict[str, InstrumentLimits] = {}
        for key, value in sorted(instruments_raw.items()):
            parts = str(key).split(":")
            if len(parts) != 3 or not all(parts):
                raise PolicyValidationError(f"instruments: key {key!r} must be venue:market:symbol")
            if not isinstance(value, Mapping):
                raise PolicyValidationError(f"instruments.{key}: expected object")
            instruments[str(key)] = InstrumentLimits.from_json(value, f"instruments.{key}")
        limits = cls(
            quote_asset=quote,
            allowed_modes=frozenset(modes),
            instruments=instruments,
            max_position_notional_quote=_dec(
                doc["max_position_notional_quote"], "max_position_notional_quote"
            ),
            max_portfolio_exposure_quote=_dec(
                doc["max_portfolio_exposure_quote"], "max_portfolio_exposure_quote"
            ),
            max_leverage=_dec(doc["max_leverage"], "max_leverage"),
            max_daily_loss_quote=_dec(doc["max_daily_loss_quote"], "max_daily_loss_quote"),
            drawdown_reduce_only_fraction=_dec(
                doc["drawdown_reduce_only_fraction"], "drawdown_reduce_only_fraction"
            ),
            drawdown_halt_fraction=_dec(doc["drawdown_halt_fraction"], "drawdown_halt_fraction"),
            max_open_positions=_int(doc["max_open_positions"], "max_open_positions", minimum=1),
            max_order_notional_quote=_dec(
                doc["max_order_notional_quote"], "max_order_notional_quote"
            ),
            max_price_deviation_fraction=_dec(
                doc["max_price_deviation_fraction"], "max_price_deviation_fraction"
            ),
            require_stop_loss=_bool(doc["require_stop_loss"], "require_stop_loss"),
            max_data_age_seconds=_int(
                doc["max_data_age_seconds"], "max_data_age_seconds", minimum=1
            ),
            duplicate_window_seconds=_int(
                doc["duplicate_window_seconds"], "duplicate_window_seconds", minimum=1
            ),
        )
        if not limits.drawdown_reduce_only_fraction <= limits.drawdown_halt_fraction < 1:
            raise PolicyValidationError(
                "drawdown thresholds: need reduce_only <= halt < 1 (fractions of peak equity)"
            )
        if limits.max_price_deviation_fraction >= 1:
            raise PolicyValidationError("max_price_deviation_fraction must be < 1")
        if limits.max_position_notional_quote > limits.max_portfolio_exposure_quote:
            raise PolicyValidationError(
                "max_position_notional_quote must not exceed max_portfolio_exposure_quote"
            )
        return limits

    def to_json(self) -> dict[str, Any]:
        """Canonical JSON form (decimal strings, sorted modes/instruments)."""
        return {
            "quote_asset": self.quote_asset,
            "allowed_modes": sorted(self.allowed_modes),
            "instruments": {k: self.instruments[k].to_json() for k in sorted(self.instruments)},
            "max_position_notional_quote": _fmt(self.max_position_notional_quote),
            "max_portfolio_exposure_quote": _fmt(self.max_portfolio_exposure_quote),
            "max_leverage": _fmt(self.max_leverage),
            "max_daily_loss_quote": _fmt(self.max_daily_loss_quote),
            "drawdown_reduce_only_fraction": _fmt(self.drawdown_reduce_only_fraction),
            "drawdown_halt_fraction": _fmt(self.drawdown_halt_fraction),
            "max_open_positions": self.max_open_positions,
            "max_order_notional_quote": _fmt(self.max_order_notional_quote),
            "max_price_deviation_fraction": _fmt(self.max_price_deviation_fraction),
            "require_stop_loss": self.require_stop_loss,
            "max_data_age_seconds": self.max_data_age_seconds,
            "duplicate_window_seconds": self.duplicate_window_seconds,
        }

    @property
    def content_hash(self) -> str:
        return sha256_json(self.to_json())


@dataclass(frozen=True)
class RiskPolicy:
    """One immutable policy version. A change is always a new ``version`` (see ``store``)."""

    policy_id: str
    version: int
    limits: RiskLimits
    created_by: Actor
    created_at: datetime
    limits_hash: str = field(init=False)

    def __post_init__(self) -> None:
        if not POLICY_ID_RE.fullmatch(self.policy_id):
            raise PolicyValidationError(f"invalid policy_id {self.policy_id!r}")
        if self.version < 1:
            raise PolicyValidationError("version must be >= 1")
        object.__setattr__(self, "created_at", ensure_utc(self.created_at))
        object.__setattr__(self, "limits_hash", self.limits.content_hash)

    def to_json(self) -> dict[str, Any]:
        return {
            "policy_id": self.policy_id,
            "version": self.version,
            "limits": self.limits.to_json(),
            "limits_hash": self.limits_hash,
            "created_by": {"type": self.created_by.type, "id": self.created_by.id},
            "created_at": to_iso_z(self.created_at),
        }

    @classmethod
    def from_json(cls, doc: Mapping[str, Any]) -> RiskPolicy:
        """Parse a full policy document (e.g. ``policy-show`` output or an offline policy file)."""
        try:
            policy = cls(
                policy_id=str(doc["policy_id"]),
                version=_int(doc["version"], "version", minimum=1),
                limits=RiskLimits.from_json(doc["limits"]),
                created_by=Actor.model_validate(doc["created_by"]),
                created_at=parse_utc(str(doc["created_at"])),
            )
        except KeyError as exc:
            raise PolicyValidationError(f"policy document missing {exc}") from None
        if "limits_hash" in doc and doc["limits_hash"] != policy.limits_hash:
            raise PolicyValidationError("limits_hash does not match limits")
        return policy

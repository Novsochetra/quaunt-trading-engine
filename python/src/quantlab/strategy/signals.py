"""``StrategySignal`` generation, identity and storage.

* Identity is deterministic: ``idempotency_key = '<id>:<version>:<params_hash[:16]>:<mode>
  [:<scope>]:<bar_close_time>'`` and ``signal_id = sig_<uuid5(key)>`` - re-generating the
  signal for the same closed bar, version, parameters and mode yields the same record (stored
  once). Backtest signals are scoped to their backtest request (decisions there depend on
  simulated fills).
* ``bar_close_time`` is the close of the bar whose data produced the signal; the action can only
  execute after it (next bar open in backtests).
* Backtest signals are stamped ``generated_at = bar_close_time`` (deterministic replay); paper /
  live signals use the wall clock at generation.
* :func:`latest_signal` is the paper-mode entry point (Engine 07): decision on the **latest
  closed bar** at ``as_of`` for a given position state.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

import psycopg
from psycopg.types.json import Jsonb

from quantlab.common import contract_store
from quantlab.common.hashing import deterministic_id
from quantlab.common.provenance import provenance
from quantlab.common.timeutils import ensure_utc, system_clock, to_iso_z
from quantlab.contracts import from_payload, to_payload
from quantlab.contracts.generated.strategy_signal_schema import StrategySignal
from quantlab.contracts.generated.strategy_specification_schema import StrategySpecification

if TYPE_CHECKING:
    from quantlab.strategy.backtest import DecisionRecord
    from quantlab.strategy.base import PositionView
    from quantlab.strategy.data import StrategyData

PRODUCER = "engine05.strategy.signals"
PRODUCER_VERSION = "1.0.0"


def signal_identity(  # noqa: PLR0917
    strategy_id: str,
    version: str,
    phash: str,
    mode: str,
    bar_close_time: datetime,
    scope: str | None = None,
) -> tuple[str, str]:
    """Deterministic (signal_id, idempotency_key). ``scope`` isolates backtest runs (their
    decisions depend on simulated fills and costs); paper/live signals have no scope."""
    head = f"{strategy_id}:{version}:{phash[:16]}:{mode}"
    key = (
        f"{head}:{scope}:{to_iso_z(bar_close_time)}"
        if scope
        else f"{head}:{to_iso_z(bar_close_time)}"
    )
    return deterministic_id("sig", key), key


def signal_from_record(
    spec: StrategySpecification,
    rec: DecisionRecord,
    *,
    mode: str = "backtest",
    feature_refs: Mapping[str, tuple[str, str]] | None = None,
    sources: list[dict[str, Any]] | None = None,
    generated_at: datetime | None = None,
) -> StrategySignal:
    """Contract for a decision. ``feature_refs``: column -> (unit, feature_ref)."""
    refs = feature_refs or {}
    feats = []
    for name, value in rec.features.items():
        unit, ref = refs.get(name, ("unknown", f"{name}@1"))
        feats.append(
            {
                "name": name,
                "value": value,
                "unit": unit,
                "status": "derived" if value is not None else "unavailable",
                "feature_ref": ref,
                "observed_at": to_iso_z(rec.bar_close_time),
            }
        )
    gen = rec.bar_close_time if mode == "backtest" else (generated_at or system_clock())
    d = rec.decision
    reason = d.reason if rec.executed else f"{d.reason} [not executed: {rec.note}]"
    payload = {
        "schema_version": "1.0.0",
        "signal_id": rec.signal_id,
        "strategy": {"strategy_id": spec.strategy_id, "strategy_version": spec.version},
        "instrument": spec.instrument.model_dump(mode="json"),
        "timeframe": spec.timeframe,
        "bar_close_time": to_iso_z(rec.bar_close_time),
        "generated_at": to_iso_z(gen),
        "action": d.action,
        "target_exposure": max(-1.0, min(1.0, d.target_exposure)),
        "reason": reason,
        "rule_ids": list(d.rule_ids),
        "features": feats,
        "regime_id": rec.regime_label,
        "mode": mode,
        "idempotency_key": rec.idempotency_key,
        "provenance": provenance(PRODUCER, PRODUCER_VERSION, sources, created_at=gen),
    }
    return from_payload(StrategySignal, payload)


def feature_refs_of(impl: Any) -> dict[str, tuple[str, str]]:
    return {sf.column: (sf.unit, sf.feature_ref) for sf in impl.signal_features}


def latest_signal(
    spec: StrategySpecification,
    data: StrategyData,
    position: PositionView,
    as_of: datetime,
    *,
    mode: str = "paper",
    overrides: Iterable[Mapping[str, Any]] = (),
) -> StrategySignal:
    """Signal for the latest bar closed at ``as_of`` (``hold`` included) given ``position``.

    Uses only candles with ``close_time <= as_of``; the engine-level regime gate applies.
    """
    from quantlab.strategy.backtest import (  # noqa: PLC0415 - avoid import cycle
        DecisionRecord,
        _features,
        gated_decision,
        prepare_frame,
    )
    from quantlab.strategy.base import RegimeGate, Row, column_arrays  # noqa: PLC0415
    from quantlab.strategy.spec import effective_params, load_impl, params_hash  # noqa: PLC0415

    as_of = ensure_utc(as_of)
    impl = load_impl(spec)
    params = effective_params(spec, overrides)
    frame = prepare_frame(spec, data, params, impl)
    frame = frame.filter(frame["close_time"] <= as_of)
    if frame.height == 0:
        raise ValueError(f"no closed bar at {as_of}")
    cols = column_arrays(frame)
    row = Row(cols, frame.height - 1)
    gate = RegimeGate.from_spec(spec.regime_constraints.model_dump())
    d, _ = gated_decision(impl, row, position, params, gate)
    close_time = row.t("close_time")
    sid, key = signal_identity(
        spec.strategy_id, spec.version, params_hash(params), mode, close_time
    )
    rec = DecisionRecord(
        bar_open_time=row.t("open_time"),
        bar_close_time=close_time,
        decision=d,
        regime_label=row.s("regime_label") if row.has("regime_label") else None,
        features=_features(impl, row),
        signal_id=sid,
        idempotency_key=key,
        executed=True,
    )
    return signal_from_record(
        spec, rec, mode=mode, feature_refs=feature_refs_of(impl), sources=data.source_refs()
    )


def store_signal(
    conn: psycopg.Connection[Any],
    signal: StrategySignal,
    *,
    backtest_run_id: str | None = None,
    publish_contract: bool | None = None,
) -> bool:
    """Persist (idempotent on ``idempotency_key``). Paper/live signals are also published to
    the contract store. Returns True if newly stored."""
    payload = to_payload(signal)
    row = conn.execute(
        """INSERT INTO strategy_signals (signal_id, idempotency_key, strategy_id, strategy_version,
               mode, bar_close_time, action, target_exposure, backtest_run_id, payload)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (idempotency_key) DO NOTHING RETURNING signal_id""",
        (
            signal.signal_id,
            signal.idempotency_key,
            signal.strategy.strategy_id,
            signal.strategy.strategy_version,
            signal.mode,
            signal.bar_close_time,
            signal.action,
            signal.target_exposure,
            backtest_run_id,
            Jsonb(payload),
        ),
    ).fetchone()
    if publish_contract if publish_contract is not None else signal.mode != "backtest":
        contract_store.publish(conn, signal)
    return row is not None

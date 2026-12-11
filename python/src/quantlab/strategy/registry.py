"""Strategy Specification Registry & versioning (tables ``strategies``, ``strategy_versions``,
``strategy_parameters``, ``strategy_version_rejections``; spec contracts in ``contract_records``).

* Versions are **immutable** (DB triggers + ``contract_store`` immutability): re-registering an
  identical spec is a no-op; a different spec under an existing version raises
  :class:`ImmutableVersionError`.
* Any rule or parameter change is a **new semver version** with ``parent_version`` and a
  non-empty ``change_reason`` (:func:`derive_version`).
* Every version is registered at stage ``research_candidate``. This module has no way to change
  a stage: promotion is Engine 06's job (``strategy_approvals``), so a strategy cannot approve
  itself.
* Rejected versions are kept, with the reason, in ``strategy_version_rejections``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from quantlab.common import contract_store
from quantlab.common.log import get_logger, log_event
from quantlab.common.provenance import provenance
from quantlab.contracts import from_payload, to_payload
from quantlab.contracts.generated.strategy_specification_schema import StrategySpecification
from quantlab.strategy.base import ParamValue
from quantlab.strategy.spec import (
    PRODUCER,
    PRODUCER_VERSION,
    SpecValidationError,
    parse_semver,
    semantic_hash,
    validate_spec,
)

log = get_logger(__name__)


class ImmutableVersionError(RuntimeError):
    pass


class UnknownStrategyError(LookupError):
    pass


def parse_actor(actor: str) -> tuple[str, str]:
    """``'human:alice'`` -> ('human', 'human:alice'); bare ids are treated as human."""
    kind, sep, ident = actor.partition(":")
    if not sep:
        return "human", f"human:{actor}"
    if kind not in {"human", "system", "ai"} or not ident:
        raise ValueError(f"invalid actor {actor!r}; use human:<id>, system:<id> or ai:<id>")
    return kind, actor


def _instrument_id(spec: StrategySpecification) -> str:
    i = spec.instrument
    return f"{i.venue}:{i.market_type}:{i.symbol}"


def register(conn: psycopg.Connection[Any], spec: StrategySpecification, actor: str) -> bool:
    """Register a version. Returns True if new, False if the identical version exists."""
    validate_spec(spec, for_registration=True)
    parse_actor(actor)
    payload = to_payload(spec)
    sem = semantic_hash(spec)
    existing = conn.execute(
        "SELECT semantic_hash FROM strategy_versions WHERE strategy_id=%s AND version=%s",
        (spec.strategy_id, spec.version),
    ).fetchone()
    if existing is not None:
        if existing["semantic_hash"] != sem:
            raise ImmutableVersionError(
                f"{spec.strategy_id} {spec.version} already registered with different content; "
                "create a new version (derive_version) instead"
            )
        return False
    parent = spec.parent_version.root if spec.parent_version is not None else None
    known = conn.execute(
        "SELECT family, instrument_id, timeframe FROM strategies WHERE strategy_id=%s",
        (spec.strategy_id,),
    ).fetchone()
    if known is None:
        if parent is not None:
            raise SpecValidationError("first version of a strategy cannot have a parent_version")
        conn.execute(
            """INSERT INTO strategies (strategy_id, name, family, instrument_id, timeframe, created_by)
               VALUES (%s,%s,%s,%s,%s,%s)""",
            (spec.strategy_id, spec.name, spec.family, _instrument_id(spec), spec.timeframe, actor),
        )
    else:
        if parent is None:
            raise SpecValidationError(
                f"{spec.strategy_id} exists: a new version needs parent_version and change_reason"
            )
        if known["family"] != spec.family or known["instrument_id"] != _instrument_id(spec):
            raise SpecValidationError("family / instrument cannot change between versions")
        if get_spec(conn, spec.strategy_id, parent) is None:
            raise SpecValidationError(f"parent version {parent} does not exist")
    conn.execute(
        """INSERT INTO strategy_versions (strategy_id, version, parent_version, change_reason,
               registered_stage, spec, semantic_hash, code_module, code_entrypoint, code_commit,
               created_by)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            spec.strategy_id,
            spec.version,
            parent,
            spec.change_reason,
            spec.stage,
            Jsonb(payload),
            sem,
            spec.code_ref.module,
            spec.code_ref.entrypoint,
            spec.code_ref.code_commit,
            actor,
        ),
    )
    for p in spec.parameters:
        conn.execute(
            """INSERT INTO strategy_parameters (strategy_id, version, name, value, rationale, research_ref)
               VALUES (%s,%s,%s,%s,%s,%s)""",
            (spec.strategy_id, spec.version, p.name, Jsonb(p.value), p.rationale, p.research_ref),
        )
    contract_store.publish(conn, spec)
    kind, actor_id = parse_actor(actor)
    contract_store.audit(
        conn,
        actor_type=kind,
        actor_id=actor_id,
        action="strategy_version_registered",
        subject_type="strategy_version",
        subject_id=f"{spec.strategy_id}@{spec.version}",
        details={
            "parent_version": parent,
            "change_reason": spec.change_reason,
            "semantic_hash": sem,
        },
    )
    log_event(log, "strategy_registered", strategy_id=spec.strategy_id, version=spec.version)
    return True


def get_spec(
    conn: psycopg.Connection[Any], strategy_id: str, version: str
) -> StrategySpecification | None:
    row = conn.execute(
        "SELECT spec FROM strategy_versions WHERE strategy_id=%s AND version=%s",
        (strategy_id, version),
    ).fetchone()
    return None if row is None else from_payload(StrategySpecification, row["spec"])


def require_spec(
    conn: psycopg.Connection[Any], strategy_id: str, version: str
) -> StrategySpecification:
    spec = get_spec(conn, strategy_id, version)
    if spec is None:
        raise UnknownStrategyError(f"{strategy_id} {version} is not registered")
    return spec


def latest_version(conn: psycopg.Connection[Any], strategy_id: str) -> str | None:
    rows = conn.execute(
        "SELECT version FROM strategy_versions WHERE strategy_id=%s", (strategy_id,)
    ).fetchall()
    versions = [str(r["version"]) for r in rows]
    return max(versions, key=parse_semver) if versions else None


def list_versions(
    conn: psycopg.Connection[Any], strategy_id: str | None = None
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT v.strategy_id, v.version, v.parent_version, v.change_reason, s.name, s.family,
                  v.code_commit, v.created_by, v.created_at,
                  (SELECT count(*) FROM strategy_version_rejections r
                    WHERE r.strategy_id=v.strategy_id AND r.version=v.version) AS rejections
           FROM strategy_versions v JOIN strategies s USING (strategy_id)
           WHERE %s::text IS NULL OR v.strategy_id = %s
           ORDER BY v.strategy_id, v.created_at""",
        (strategy_id, strategy_id),
    ).fetchall()
    return [dict(r) for r in rows]


def derive_version(  # noqa: PLR0917
    conn: psycopg.Connection[Any],
    strategy_id: str,
    parent_version: str,
    new_version: str,
    change_reason: str,
    actor: str,
    *,
    parameter_changes: Mapping[str, tuple[ParamValue, str, str | None]] | None = None,
    spec_changes: Mapping[str, Any] | None = None,
) -> StrategySpecification:
    """Explicitly create a new version from ``parent_version``.

    ``parameter_changes``: name -> (value, rationale, research_ref) - a changed parameter must
    carry a new rationale. ``spec_changes``: top-level spec fields to replace (rules etc.).
    """
    if not change_reason.strip():
        raise SpecValidationError("change_reason is required")
    parent = require_spec(conn, strategy_id, parent_version)
    body = to_payload(parent)
    body.pop("provenance")
    for key, value in (spec_changes or {}).items():
        if key in {
            "strategy_id",
            "version",
            "stage",
            "parent_version",
            "change_reason",
            "provenance",
        }:
            raise SpecValidationError(f"{key} cannot be changed through spec_changes")
        body[key] = value
    params = {p["name"]: p for p in body["parameters"]}
    for name, (value, rationale, ref) in (parameter_changes or {}).items():
        if name not in params:
            raise SpecValidationError(f"unknown parameter {name}")
        params[name] = {"name": name, "value": value, "rationale": rationale, "research_ref": ref}
    body["parameters"] = list(params.values())
    if "max_holding_bars" in params:
        mh = params["max_holding_bars"]["value"]
        body["max_holding_bars"] = mh if mh else None
    if (
        "atr_stop_mult" in params
        and body.get("stop_loss")
        and body["stop_loss"]["type"] == "atr_multiple"
    ):
        body["stop_loss"] = {**body["stop_loss"], "value": params["atr_stop_mult"]["value"]}
    body.update(
        version=new_version,
        parent_version=parent_version,
        change_reason=change_reason,
        stage="research_candidate",
    )
    body["code_ref"] = {**body["code_ref"], "code_commit": None}
    from quantlab.strategy.spec import spec_from_document  # noqa: PLC0415

    spec = spec_from_document(body, notes=f"derived from {strategy_id}@{parent_version} by {actor}")
    register(conn, spec, actor)
    return spec


def reject_version(  # noqa: PLR0917
    conn: psycopg.Connection[Any],
    strategy_id: str,
    version: str,
    reason: str,
    actor: str,
    evidence: Mapping[str, Any] | None = None,
) -> None:
    """Record a research rejection (the version itself stays, unchanged and queryable)."""
    require_spec(conn, strategy_id, version)
    if not reason.strip():
        raise ValueError("a rejection needs a reason")
    conn.execute(
        """INSERT INTO strategy_version_rejections (strategy_id, version, reason, evidence, actor)
           VALUES (%s,%s,%s,%s,%s)""",
        (strategy_id, version, reason, Jsonb(dict(evidence or {})), actor),
    )
    kind, actor_id = parse_actor(actor)
    contract_store.audit(
        conn,
        actor_type=kind,
        actor_id=actor_id,
        action="strategy_version_rejected",
        subject_type="strategy_version",
        subject_id=f"{strategy_id}@{version}",
        details={"reason": reason, **dict(evidence or {})},
    )


def rejections(
    conn: psycopg.Connection[Any], strategy_id: str | None = None
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT strategy_id, version, reason, evidence, actor, created_at
           FROM strategy_version_rejections WHERE %s::text IS NULL OR strategy_id=%s
           ORDER BY created_at""",
        (strategy_id, strategy_id),
    ).fetchall()
    return [dict(r) for r in rows]


def producer_provenance(notes: str | None = None) -> dict[str, Any]:
    return provenance(PRODUCER, PRODUCER_VERSION, notes=notes)

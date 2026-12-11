"""Persist and read validated contract records (``contract_records`` table, append-only).

Publishing is idempotent: re-publishing an identical payload under the same key is a no-op;
publishing a *different* payload under an existing key raises (records are immutable - create a
new record id or a new version instead).
"""

from __future__ import annotations

from typing import Any, TypeVar

import psycopg
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from quantlab.common.hashing import sha256_json
from quantlab.contracts import contract_name_of, from_payload, to_payload

M = TypeVar("M", bound=BaseModel)

# Contracts whose natural key is not a single '<x>_id' field.
_COMPOSITE_KEYS: dict[str, tuple[str, ...]] = {
    "FeatureDefinition": ("name", "version"),
    "StrategySpecification": ("strategy_id", "version"),
}


class ImmutableRecordError(RuntimeError):
    pass


def record_key(contract_type: str, payload: dict[str, Any]) -> str:
    if contract_type in _COMPOSITE_KEYS:
        return "@".join(str(payload[k]) for k in _COMPOSITE_KEYS[contract_type])
    for name, value in payload.items():
        if name.endswith("_id") and isinstance(value, str):
            return value
    raise KeyError(f"cannot determine record key for {contract_type}")


def publish(conn: psycopg.Connection[Any], model: BaseModel) -> str:
    """Validate and persist a contract record. Returns its record key."""
    contract_type = contract_name_of(model)
    payload = to_payload(model)
    key = record_key(contract_type, payload)
    digest = sha256_json(payload)
    row = conn.execute(
        """INSERT INTO contract_records
               (contract_type, record_key, schema_version, producer, payload, payload_hash)
           VALUES (%s, %s, %s, %s, %s, %s)
           ON CONFLICT (contract_type, record_key) DO NOTHING
           RETURNING record_key""",
        (
            contract_type,
            key,
            payload["schema_version"],
            payload["provenance"]["producer"],
            Jsonb(payload),
            digest,
        ),
    ).fetchone()
    if row is None:
        existing = conn.execute(
            "SELECT payload_hash FROM contract_records WHERE contract_type=%s AND record_key=%s",
            (contract_type, key),
        ).fetchone()
        if existing is None or existing["payload_hash"] != digest:
            raise ImmutableRecordError(
                f"{contract_type} {key} already exists with different content"
            )
    return key


def get(conn: psycopg.Connection[Any], model_cls: type[M], key: str) -> M | None:
    row = conn.execute(
        "SELECT payload FROM contract_records WHERE contract_type=%s AND record_key=%s",
        (model_cls.__name__, key),
    ).fetchone()
    return None if row is None else from_payload(model_cls, row["payload"])


def latest(conn: psycopg.Connection[Any], model_cls: type[M], limit: int = 50) -> list[M]:
    rows = conn.execute(
        """SELECT payload FROM contract_records WHERE contract_type=%s
           ORDER BY created_at DESC, record_key DESC LIMIT %s""",
        (model_cls.__name__, limit),
    ).fetchall()
    return [from_payload(model_cls, r["payload"]) for r in rows]


def audit(
    conn: psycopg.Connection[Any],
    *,
    actor_type: str,
    actor_id: str,
    action: str,
    subject_type: str,
    subject_id: str,
    details: dict[str, Any] | None = None,
) -> None:
    """Append an audit log entry (table is append-only)."""
    conn.execute(
        """INSERT INTO audit_logs (actor_type, actor_id, action, subject_type, subject_id, details)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        (actor_type, actor_id, action, subject_type, subject_id, Jsonb(details or {})),
    )

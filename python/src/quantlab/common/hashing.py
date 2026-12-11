"""Deterministic hashing and identifiers."""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any

_NAMESPACE = uuid.UUID("6f1e0d4a-2b7c-4e59-9a51-3c1f0b8e7d22")


def canonical_json(obj: Any) -> str:
    """Stable JSON encoding (sorted keys, no whitespace) for hashing."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=False)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_json(obj: Any) -> str:
    return sha256_bytes(canonical_json(obj).encode())


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(chunk):
            h.update(block)
    return h.hexdigest()


def deterministic_id(prefix: str, *parts: Any) -> str:
    """Idempotent identifier derived from its natural key, e.g. ``ds_<uuid5>``."""
    return f"{prefix}_{uuid.uuid5(_NAMESPACE, canonical_json(list(parts))).hex}"


def new_id(prefix: str) -> str:
    """Random identifier for records with no natural key."""
    return f"{prefix}_{uuid.uuid4().hex}"

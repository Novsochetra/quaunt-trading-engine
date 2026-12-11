"""Shared data contracts.

The canonical definitions are the JSON Schema files in ``contracts/schemas``. Pydantic models in
``quantlab.contracts.generated`` are generated from them (``pnpm contracts:gen``).

Every payload that crosses an engine boundary or is persisted must go through :func:`to_payload`
(model -> validated JSON-compatible dict) or :func:`from_payload` (dict -> validated model). Both
validate against the canonical JSON Schema, which also enforces conditional rules (``if/then``)
and UTC ``Z`` timestamps that Pydantic models alone cannot express.
"""

from __future__ import annotations

from quantlab.contracts.registry import (
    CONTRACTS,
    ContractValidationError,
    contract_name_of,
    from_payload,
    model_for,
    schema_for,
    to_payload,
    validate_payload,
)

__all__ = [
    "CONTRACTS",
    "ContractValidationError",
    "contract_name_of",
    "from_payload",
    "model_for",
    "schema_for",
    "to_payload",
    "validate_payload",
]

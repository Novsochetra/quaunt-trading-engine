"""Contract registry: maps contract titles to JSON Schemas and generated Pydantic models."""

from __future__ import annotations

import importlib
import json
from functools import cache
from pathlib import Path
from typing import Any, TypeVar

from jsonschema import Draft202012Validator, FormatChecker
from pydantic import BaseModel
from referencing import Registry, Resource

from quantlab.common.paths import contracts_dir

M = TypeVar("M", bound=BaseModel)


class ContractValidationError(ValueError):
    """Raised when a payload does not satisfy its canonical JSON Schema."""

    def __init__(self, contract: str, errors: list[str]) -> None:
        self.contract = contract
        self.errors = errors
        super().__init__(f"{contract} payload invalid: " + "; ".join(errors[:10]))


@cache
def _schemas() -> dict[str, tuple[Path, dict[str, Any]]]:
    """title -> (path, schema) for every contract schema (excluding common)."""
    out: dict[str, tuple[Path, dict[str, Any]]] = {}
    for path in sorted(contracts_dir().glob("*.schema.json")):
        schema = json.loads(path.read_text())
        if path.name == "common.schema.json":
            continue
        out[schema["title"]] = (path, schema)
    return out


@cache
def _registry() -> Registry:
    resources = []
    for path in contracts_dir().glob("*.schema.json"):
        schema = json.loads(path.read_text())
        res = Resource.from_contents(schema)
        resources.append((schema["$id"], res))
        resources.append((path.name, res))
    return Registry().with_resources(resources)


@cache
def _validator(title: str) -> Draft202012Validator:
    _, schema = _schemas()[title]
    return Draft202012Validator(schema, registry=_registry(), format_checker=FormatChecker())


CONTRACTS: tuple[str, ...] = ()


def _contracts() -> tuple[str, ...]:
    return tuple(sorted(_schemas()))


def schema_for(title: str) -> dict[str, Any]:
    return _schemas()[title][1]


@cache
def model_for(title: str) -> type[BaseModel]:
    path, _ = _schemas()[title]
    module_name = path.name.replace(".schema.json", "_schema")
    module = importlib.import_module(f"quantlab.contracts.generated.{module_name}")
    model = getattr(module, title)
    assert isinstance(model, type) and issubclass(model, BaseModel)
    return model


def contract_name_of(model: BaseModel) -> str:
    title = type(model).__name__
    if title not in _schemas():
        raise KeyError(f"{title} is not a registered contract")
    return title


def validate_payload(title: str, payload: dict[str, Any]) -> None:
    """Validate a JSON-compatible payload against the canonical schema."""
    errors = sorted(_validator(title).iter_errors(payload), key=lambda e: list(e.absolute_path))
    if errors:
        raise ContractValidationError(
            title,
            [f"{'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message}" for e in errors],
        )


def to_payload(model: BaseModel) -> dict[str, Any]:
    """Serialize a contract model to a JSON-compatible dict and validate it."""
    title = contract_name_of(model)
    payload: dict[str, Any] = model.model_dump(mode="json")
    validate_payload(title, payload)
    return payload


def from_payload(model_cls: type[M], payload: dict[str, Any]) -> M:
    """Validate a payload against the canonical schema and parse it into ``model_cls``."""
    validate_payload(model_cls.__name__, payload)
    return model_cls.model_validate(payload)


CONTRACTS = _contracts()

"""Strategy specifications: loading, validation, parameters, ``code_ref`` resolution.

A specification is the ``StrategySpecification`` contract. Spec files (``strategy/specs``)
contain every field except ``provenance`` and ``code_ref.code_commit``, which are filled at
registration. Validation rules beyond the JSON Schema (:func:`validate_spec`):

* ``code_ref.module`` must live under ``quantlab.strategy.`` (spec files cannot make the lab
  import arbitrary code) and ``entrypoint`` must resolve to a strategy implementation;
* every parameter the implementation reads is declared (with rationale + research ref) and
  names are unique - code has no hidden threshold defaults;
* ``max_holding_bars`` and an ``atr_multiple`` stop must agree with their parameters;
* spot instruments cannot have short entry rules or ``allow_short = true``;
* registration stage must be ``research_candidate`` (stage changes belong to Engine 06).
"""

from __future__ import annotations

import importlib
import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, cast

from quantlab.common.hashing import sha256_json
from quantlab.common.provenance import code_commit, provenance
from quantlab.contracts import from_payload, to_payload
from quantlab.contracts.generated.strategy_specification_schema import StrategySpecification
from quantlab.strategy.base import ParamValue, StrategyImpl

PRODUCER = "engine05.strategy.registry"
PRODUCER_VERSION = "1.0.0"
REGISTRATION_STAGE = "research_candidate"
ALLOWED_CODE_PREFIX = "quantlab.strategy."
SPEC_DIR = Path(__file__).resolve().parent / "specs"


class SpecValidationError(ValueError):
    pass


def parse_semver(v: str) -> tuple[int, int, int]:
    parts = v.split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        raise SpecValidationError(f"invalid semver {v!r}")
    return int(parts[0]), int(parts[1]), int(parts[2])


def load_impl(spec: StrategySpecification) -> StrategyImpl:
    module = spec.code_ref.module
    if not module.startswith(ALLOWED_CODE_PREFIX):
        raise SpecValidationError(f"code_ref module {module!r} must be under {ALLOWED_CODE_PREFIX}")
    try:
        mod = importlib.import_module(module)
    except ImportError as exc:
        raise SpecValidationError(f"cannot import {module}: {exc}") from exc
    cls = getattr(mod, spec.code_ref.entrypoint, None)
    if cls is None or not isinstance(cls, type):
        raise SpecValidationError(f"{module}:{spec.code_ref.entrypoint} is not a class")
    impl = cls()
    for attr in ("required_params", "signal_features", "features", "decide"):
        if not hasattr(impl, attr):
            raise SpecValidationError(f"{module}:{spec.code_ref.entrypoint} lacks {attr}")
    return cast(StrategyImpl, impl)


def spec_params(spec: StrategySpecification) -> dict[str, ParamValue]:
    return {p.name: p.value for p in spec.parameters}


def _same_kind(a: ParamValue, b: ParamValue) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool)
    if isinstance(a, str) or isinstance(b, str):
        return isinstance(a, str) and isinstance(b, str)
    return True


def effective_params(
    spec: StrategySpecification, overrides: Iterable[Mapping[str, Any]] = ()
) -> dict[str, ParamValue]:
    """Spec parameters with explicit overrides (each must name an existing parameter and keep
    its type; overrides carry their own rationale in the ``BacktestRequest``)."""
    params = spec_params(spec)
    for o in overrides:
        name = str(o["name"])
        if name not in params:
            raise SpecValidationError(f"override of unknown parameter {name!r}")
        value = cast(ParamValue, o["value"])
        if not _same_kind(params[name], value):
            raise SpecValidationError(f"override {name}={value!r} changes the parameter type")
        params[name] = value
    return params


def params_hash(params: Mapping[str, ParamValue]) -> str:
    return sha256_json(dict(sorted(params.items())))


def validate_spec(spec: StrategySpecification, *, for_registration: bool = True) -> StrategyImpl:
    if for_registration and spec.stage != REGISTRATION_STAGE:
        raise SpecValidationError(
            f"a new strategy version is registered as {REGISTRATION_STAGE!r}; stage "
            f"{spec.stage!r} can only be granted by Engine 06 (no self-approval)"
        )
    names = [p.name for p in spec.parameters]
    if len(set(names)) != len(names):
        raise SpecValidationError("duplicate parameter names")
    for p in spec.parameters:
        if not p.rationale.strip():
            raise SpecValidationError(f"parameter {p.name} needs a rationale")
    impl = load_impl(spec)
    missing = [n for n in impl.required_params if n not in names]
    if missing:
        raise SpecValidationError(
            f"parameters required by the implementation are missing: {missing}"
        )
    params = spec_params(spec)
    if "max_holding_bars" in params:
        declared = params["max_holding_bars"]
        if (spec.max_holding_bars or 0) != (declared or 0):
            raise SpecValidationError("max_holding_bars field and parameter disagree")
    if (
        spec.stop_loss is not None
        and spec.stop_loss.type == "atr_multiple"
        and params.get("atr_stop_mult") != spec.stop_loss.value
    ):
        raise SpecValidationError("stop_loss.value must equal parameter atr_stop_mult")
    shorts = any(r.side == "short" for r in spec.entry_rules) or params.get("allow_short") is True
    if spec.instrument.market_type == "spot" and shorts:
        raise SpecValidationError("spot strategies cannot short")
    if "ctx_sma_bars" in impl.required_params and spec.context_timeframe is None:
        raise SpecValidationError("this implementation needs a context_timeframe")
    rule_ids = [r.rule_id for r in spec.entry_rules] + [r.rule_id for r in spec.exit_rules]
    if len(set(rule_ids)) != len(rule_ids):
        raise SpecValidationError("rule ids must be unique")
    parse_semver(spec.version)
    if spec.parent_version is not None:
        if not (spec.change_reason or "").strip():
            raise SpecValidationError("a derived version needs a change_reason")
        if parse_semver(spec.version) <= parse_semver(spec.parent_version.root):
            raise SpecValidationError("version must be greater than parent_version")
    return impl


def spec_from_document(
    doc: Mapping[str, Any], *, notes: str | None = None
) -> StrategySpecification:
    """Complete a spec document (fill provenance and code commit) and validate the contract."""
    body = dict(doc)
    body.setdefault("schema_version", "1.0.0")
    code_ref = dict(body["code_ref"])
    if code_ref.get("code_commit") is None:
        code_ref["code_commit"] = code_commit()
    body["code_ref"] = code_ref
    if "provenance" not in body:
        sources = [
            {
                "kind": "contract",
                "ref": f"ResearchFinding:{fid}",
                "content_hash": None,
                "retrieved_at": None,
            }
            for fid in body.get("research_finding_ids", [])
        ]
        body["provenance"] = provenance(PRODUCER, PRODUCER_VERSION, sources, notes=notes)
    return from_payload(StrategySpecification, body)


def load_spec_file(path: Path) -> StrategySpecification:
    return spec_from_document(json.loads(path.read_text()), notes=f"spec file {path.name}")


def builtin_spec_paths() -> list[Path]:
    return sorted(SPEC_DIR.glob("*.json"))


def builtin_spec(strategy_id: str) -> StrategySpecification:
    path = SPEC_DIR / f"{strategy_id}.json"
    if not path.exists():
        raise KeyError(f"no built-in spec {strategy_id}")
    return load_spec_file(path)


def spec_payload(spec: StrategySpecification) -> dict[str, Any]:
    return to_payload(spec)


def semantic_hash(spec: StrategySpecification) -> str:
    """Hash of everything that defines behaviour (excludes provenance / code commit)."""
    payload = to_payload(spec)
    payload.pop("provenance", None)
    payload["code_ref"] = {k: v for k, v in payload["code_ref"].items() if k != "code_commit"}
    return sha256_json(payload)

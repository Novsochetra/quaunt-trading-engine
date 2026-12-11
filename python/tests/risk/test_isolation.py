"""The risk core must not depend on AI, network clients or other engines."""

from __future__ import annotations

import ast
from pathlib import Path

import quantlab.risk

RISK_SRC = Path(quantlab.risk.__file__).parent
FORBIDDEN_ROOTS = {"anthropic", "httpx", "requests", "urllib", "socket", "random"}


def _imports() -> set[str]:
    found: set[str] = set()
    for path in RISK_SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                found |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                found.add(node.module)
    return found


def test_no_ai_or_network_imports() -> None:
    roots = {name.split(".")[0] for name in _imports()}
    assert not roots & FORBIDDEN_ROOTS


def test_only_common_and_contracts_from_quantlab() -> None:
    pkgs = {n.split(".")[1] for n in _imports() if n.startswith("quantlab.")}
    assert pkgs <= {"common", "contracts", "risk"}, pkgs


def test_public_api_exported() -> None:
    for name in quantlab.risk.__all__:
        assert hasattr(quantlab.risk, name), name

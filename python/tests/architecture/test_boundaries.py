"""Architecture tests: enforce engine dependency direction and keep AI out of the decision path.

Each package may import only the packages listed in ALLOWED (plus itself, ``common`` and
``contracts``). This is a static AST check over ``src/quantlab``.

The AI layer (``quantlab.ai``) sits *on top* of the engines: it may read engine code/contracts to
build context, but no engine imports it. AI results flow back only as persisted, reviewable
records (``AIOutputRecord`` and draft contracts), never as function calls in a decision path.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "quantlab"

BASE = {"common", "contracts"}
ALLOWED: dict[str, set[str]] = {
    "common": {"contracts"},
    "contracts": {"common"},
    "ai": {
        "market",
        "news",
        "research",
        "regime",
        "strategy",
        "sim",
        "validation",
        "risk",
        "execution",
    },
    "market": set(),
    "news": set(),
    "research": {"market", "news"},
    "regime": {"market", "research"},
    "sim": set(),
    "strategy": {"market", "regime", "research", "sim"},
    "risk": set(),
    "validation": {"market", "regime", "research", "strategy", "sim", "risk"},
    "execution": {"market", "regime", "strategy", "sim", "risk", "validation"},
}
ENGINES = set(ALLOWED) - {"ai", "common", "contracts"}


def _imports(pkg: str) -> dict[str, set[str]]:
    """target package -> set of importing files."""
    found: dict[str, set[str]] = {}
    for path in (SRC / pkg).rglob("*.py"):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                names = [node.module]
            for name in names:
                parts = name.split(".")
                if parts[0] == "quantlab" and len(parts) > 1:
                    found.setdefault(parts[1], set()).add(str(path.relative_to(SRC)))
    return found


@pytest.mark.parametrize("pkg", sorted(ALLOWED))
def test_package_imports_respect_boundaries(pkg: str) -> None:
    if not (SRC / pkg).is_dir():
        pytest.skip(f"{pkg} not present")
    allowed = ALLOWED[pkg] | BASE | {pkg}
    violations = {t: f for t, f in _imports(pkg).items() if t not in allowed and t not in {"cli"}}
    assert not violations, f"{pkg} has forbidden imports: {violations}"


def test_no_engine_reaches_ai() -> None:
    for pkg in ENGINES | {"common", "contracts"}:
        seen: set[str] = set()
        stack = [pkg]
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            stack.extend(ALLOWED.get(cur, set()))
        assert "ai" not in seen, f"{pkg} can reach ai transitively"

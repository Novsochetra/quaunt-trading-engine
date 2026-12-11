"""Repository-relative path resolution."""

from __future__ import annotations

import os
from functools import cache
from pathlib import Path


@cache
def repo_root() -> Path:
    """Locate the repository root (directory containing ``contracts/schemas``).

    Can be overridden with ``QUANTLAB_REPO_ROOT``.
    """
    override = os.environ.get("QUANTLAB_REPO_ROOT")
    if override:
        return Path(override).resolve()
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "contracts" / "schemas").is_dir():
            return parent
    raise RuntimeError("Cannot locate repository root; set QUANTLAB_REPO_ROOT")


def contracts_dir() -> Path:
    return repo_root() / "contracts" / "schemas"


def migrations_dir() -> Path:
    return repo_root() / "db" / "migrations"

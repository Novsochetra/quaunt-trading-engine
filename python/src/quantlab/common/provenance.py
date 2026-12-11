"""Helpers to build contract provenance blocks."""

from __future__ import annotations

import subprocess
from datetime import datetime
from functools import cache
from typing import Any

from quantlab.common.paths import repo_root
from quantlab.common.timeutils import system_clock, to_iso_z


@cache
def code_commit() -> str | None:
    """Current git commit (with '-dirty' suffix if the tree has changes), or None."""
    try:
        root = repo_root()
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "status", "--porcelain"], cwd=root, capture_output=True, text=True, check=True
        ).stdout.strip()
        return f"{sha}-dirty" if dirty else sha
    except (OSError, subprocess.CalledProcessError, RuntimeError):
        return None


def provenance(
    producer: str,
    producer_version: str,
    sources: list[dict[str, Any]] | None = None,
    created_at: datetime | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    return {
        "producer": producer,
        "producer_version": producer_version,
        "code_commit": code_commit(),
        "created_at": to_iso_z(created_at or system_clock()),
        "sources": sources or [],
        "notes": notes,
    }

"""Generate Pydantic models from the canonical JSON Schema contracts.

Usage: ``uv run python -m quantlab.contracts.codegen [--check]``

The JSON Schema files in ``contracts/schemas`` are the single source of truth. Generated code
lives in ``quantlab/contracts/generated`` and must never be edited by hand. ``--check`` fails if
the generated code is out of date (used by tests/CI).
"""

from __future__ import annotations

import argparse
import filecmp
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from quantlab.common.paths import contracts_dir

GENERATED_DIR = Path(__file__).parent / "generated"

CODEGEN_ARGS = [
    "--input-file-type",
    "jsonschema",
    "--output-model-type",
    "pydantic_v2.BaseModel",
    "--target-python-version",
    "3.12",
    "--use-annotated",
    "--field-constraints",
    "--use-standard-collections",
    "--use-union-operator",
    "--disable-timestamp",
    "--use-schema-description",
    "--use-title-as-name",
    "--enum-field-as-literal",
    "all",
    "--output-datetime-class",
    "AwareDatetime",
    "--collapse-root-models",
    "--use-default",
    "--formatters",
    "ruff-format",
]


def _generate(target: Path) -> None:
    cmd = [
        sys.executable,
        "-m",
        "datamodel_code_generator",
        "--input",
        str(contracts_dir()),
        "--output",
        str(target),
        *CODEGEN_ARGS,
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True)


def _dirs_equal(a: Path, b: Path) -> bool:
    files_a = sorted(p.relative_to(a) for p in a.rglob("*.py"))
    files_b = sorted(p.relative_to(b) for p in b.rglob("*.py"))
    if files_a != files_b:
        return False
    return all(filecmp.cmp(a / f, b / f, shallow=False) for f in files_a)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Fail if generated code is stale.")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "generated"
        _generate(out)
        if args.check:
            if not GENERATED_DIR.exists() or not _dirs_equal(out, GENERATED_DIR):
                print(
                    "Generated contract models are stale. Run: pnpm contracts:gen", file=sys.stderr
                )
                return 1
            return 0
        if GENERATED_DIR.exists():
            shutil.rmtree(GENERATED_DIR)
        shutil.copytree(out, GENERATED_DIR)
    print(f"Generated models in {GENERATED_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

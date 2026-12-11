"""``quantlab risk ...`` CLI (offline evaluation without DB; DB commands on the temp DB)."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from quantlab.contracts import to_payload
from quantlab.risk import RiskContext
from quantlab.risk.cli import main
from tests.risk.factories import (
    limits_doc,
    make_context,
    make_permission,
    make_policy,
    make_request,
)


def _write(path: Path, obj: Any) -> str:
    path.write_text(json.dumps(obj))
    return str(path)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("QUANTLAB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("QUANTLAB_LIVE_TRADING_ENABLED", raising=False)
    return tmp_path


def _eval_files(tmp: Path, **ctx: Any) -> list[str]:
    return [
        "risk",
        "evaluate",
        "--request-file",
        _write(tmp / "req.json", to_payload(make_request())),
        "--context-file",
        _write(tmp / "ctx.json", make_context(**ctx).to_json()),
        "--policy-file",
        _write(tmp / "pol.json", make_policy().to_json()),
    ]


def test_offline_evaluate_approve(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(_eval_files(env)) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "approve" and out["evaluator"] == "deterministic"


def test_offline_evaluate_reject(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(_eval_files(env, exchange_connected=False)) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "reject"


def test_offline_evaluate_invalid_input(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    args = _eval_files(env)
    _write(env / "ctx.json", {"now": "not-a-time"})
    assert main(args) == 2
    assert "invalid input" in capsys.readouterr().err


def test_context_json_roundtrip() -> None:
    ctx = make_context()
    assert RiskContext.from_json(json.loads(json.dumps(ctx.to_json()))) == ctx
    unknown = dataclasses.replace(ctx, positions=None, open_orders=None, recent_order_keys=None)
    assert RiskContext.from_json(unknown.to_json()) == unknown


def test_invalid_actor(env: Path) -> None:
    with pytest.raises(SystemExit):
        main(["risk", "kill-switch", "engage", "--reason", "x", "--actor", "robot"])


@pytest.mark.integration
def test_db_commands(
    env: Path,
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("QUANTLAB_DATABASE_URL", database_url)
    pol = _write(env / "p.json", {"policy_id": "cli_core", "limits": limits_doc()})

    assert main(["risk", "policy-create", "--file", pol, "--actor", "ai:claude"]) == 1
    assert "refused" in capsys.readouterr().err
    assert main(["risk", "policy-create", "--file", pol, "--actor", "human:alice"]) == 0
    assert json.loads(capsys.readouterr().out)["version"] == 1
    bad = _write(env / "bad.json", {"policy_id": "cli_core", "limits": {"max_leverage": 1.5}})
    assert main(["risk", "policy-create", "--file", bad, "--actor", "human:alice"]) == 2
    capsys.readouterr()
    assert main(["risk", "policy-show", "--policy-id", "cli_core"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["created_by"] == {"type": "human", "id": "alice"}
    assert main(["risk", "policy-show", "--policy-id", "missing"]) == 1
    capsys.readouterr()

    # offline evaluate loading the policy named by the permission from the DB
    ctx = make_context(permission=make_permission(risk_policy_id="cli_core"))
    args = [
        "risk",
        "evaluate",
        "--request-file",
        _write(env / "r.json", to_payload(make_request(request_id="req_cli"))),
        "--context-file",
        _write(env / "c.json", ctx.to_json()),
        "--record",
    ]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["policy_id"] == "cli_core"

    try:
        assert (
            main(["risk", "kill-switch", "engage", "--reason", "drill", "--actor", "system:ops"])
            == 0
        )
        assert json.loads(capsys.readouterr().out)["recorded_in"] == "db"
        assert main(["risk", "kill-switch", "status"]) == 0
        assert json.loads(capsys.readouterr().out)["engaged"] is True
        assert (
            main(["risk", "kill-switch", "disengage", "--reason", "ok", "--actor", "ai:claude"])
            == 1
        )
        capsys.readouterr()
    finally:
        assert (
            main(
                [
                    "risk",
                    "kill-switch",
                    "disengage",
                    "--reason",
                    "drill over",
                    "--actor",
                    "human:alice",
                ]
            )
            == 0
        )
    assert json.loads(capsys.readouterr().out)["engaged"] is False


def test_engage_without_db_writes_file(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("QUANTLAB_DATABASE_URL", "postgresql://nobody:nothing@127.0.0.1:1/none")
    assert (
        main(["risk", "kill-switch", "engage", "--reason", "db down", "--actor", "human:alice"])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["recorded_in"] == "file"
    assert (env / "data" / "KILL_SWITCH").exists()
    assert main(["risk", "kill-switch", "status"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["engaged"] is True and st["file_present"] is True

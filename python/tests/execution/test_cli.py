"""``quantlab execution ...`` CLI end to end (temp DB, SYNTHETIC datasets)."""

from __future__ import annotations

import argparse
import json
from datetime import timedelta

import pytest

from quantlab.common.datasets import DatasetStore
from quantlab.common.timeutils import to_iso_z
from quantlab.execution import cli
from tests.execution.conftest import PAPER_START, World

pytestmark = pytest.mark.integration


def _main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="quantlab")
    cli.register(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args(argv)
    rc: int = args.func(args)
    return rc


def test_cli_paper_run_step_and_inspection(
    promoted: World,
    xstore: DatasetStore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("QUANTLAB_DATABASE_URL", promoted.url)
    monkeypatch.setenv("QUANTLAB_DATA_DIR", str(xstore.data_dir))
    sid, ver = promoted.spec.strategy_id, promoted.spec.version
    end = PAPER_START + timedelta(hours=120)
    base = ["execution", "paper-run", "--strategy", sid, "--version", ver]
    rc = _main([*base, "--start", to_iso_z(PAPER_START), "--end", to_iso_z(end), "--label", "cli"])
    run = json.loads(capsys.readouterr().out)
    assert rc == 0 and run["status"] == "completed" and run["cycles"] == 120
    session = run["session_id"]
    assert run["health"]["status"] in ("healthy", "watch", "degraded")
    # cron-style forward step on the next closed bar (simulated clock)
    now = end + timedelta(hours=1, seconds=1)
    step = ["execution", "paper-step", "--strategy", sid, "--version", ver, "--label", "cli-fwd"]
    assert _main([*step, "--now", to_iso_z(now)]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["cycles"] == 1
    assert _main([*step, "--now", to_iso_z(now)]) == 0  # same bar again: nothing to do
    assert json.loads(capsys.readouterr().out)["cycles"] == 0
    assert _main([*step, "--now", to_iso_z(now + timedelta(hours=3))]) == 0  # catch-up
    caught = json.loads(capsys.readouterr().out)
    assert [c["outcome"] for c in caught["cycles_detail"]][:2] == ["processed", "processed"]
    assert caught["cycles"] == 3
    for cmd in (
        ["execution", "sessions"],
        ["execution", "orders", "--session", session],
        ["execution", "positions", "--session", session],
        ["execution", "health-report", "--session", session],
        ["execution", "kill-switch-status"],
    ):
        assert _main(cmd) == 0, cmd
        json.loads(capsys.readouterr().out)
    assert _main(["execution", "orders", "--session", "nope"]) == 1

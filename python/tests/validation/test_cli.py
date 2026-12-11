"""``quantlab validation ...`` CLI on the temporary DB (SYNTHETIC data and strategy)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import psycopg
import pytest

from quantlab.common.datasets import DatasetStore
from quantlab.strategy import registry
from quantlab.validation import cli
from tests.validation.synthetic import hours, make_spec, synthetic_candles, write_datasets


class _SharedConn:
    """Lets the CLI use the test's connection; its commits are deferred to the test rollback."""

    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self._conn = conn

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    def __enter__(self) -> _SharedConn:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None


def _main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="quantlab")
    cli.register(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args(["validation", *argv])
    result: int = args.func(args)
    return result


def _iso(h: int) -> str:
    return hours(h).isoformat()


@pytest.mark.integration
def test_cli_commands(
    db: psycopg.Connection[Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = DatasetStore(tmp_path / "data")
    write_datasets(db, store, synthetic_candles(2500, 21, trend_len=300))
    registry.register(
        db,
        make_spec("SYN-070", "SynSmaTrend", {"fast_bars": 12, "slow_bars": 48, "exposure": 0.5}),
        "human:alice",
    )
    monkeypatch.setenv("QUANTLAB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(cli, "connect", lambda *_a, **_k: _SharedConn(db))
    sv = ["--strategy", "SYN-070", "--version", "1.0.0"]

    assert _main(["run", *sv, "--stage", "exploratory_backtest", "--actor", "robot"]) == 2
    assert "invalid actor" in capsys.readouterr().err
    assert _main(["run", *sv, "--stage", "exploratory_backtest"]) == 2  # no split declared
    assert "no split declared" in capsys.readouterr().err

    windows = [
        "--is-start",
        _iso(100),
        "--is-end",
        _iso(1600),
        "--oos-start",
        _iso(1600),
        "--oos-end",
        _iso(2490),
    ]
    code = _main(["run", *sv, "--stage", "methodology_review", *windows, "--stress", "2"])
    out = json.loads(capsys.readouterr().out)
    assert code == (0 if out["decision"] == "pass" else 1)
    assert out["target_stage"] == "methodology_review" and out["transition"] is None
    rid = out["report_id"]
    # the split is now declared: later runs may omit the windows
    _main(["run", *sv, "--stage", "exploratory_backtest", "--apply"])
    applied = json.loads(capsys.readouterr().out)
    assert applied["transition"]["stage_to"] in {
        "exploratory_backtest",
        "research_candidate",
        "rejected",
    }

    assert _main(["report", "--id", rid]) == 0
    assert "methodology_review" in capsys.readouterr().out
    assert _main(["report", "--id", rid, "--json", "--metrics"]) == 0
    assert "is.deflated_sharpe" in json.loads(capsys.readouterr().out)["metrics"]
    assert _main(["report", "--id", "vrep_missing"]) == 2
    capsys.readouterr()
    assert _main(["list", *sv]) == 0
    assert rid in capsys.readouterr().out

    assert _main(["status", *sv]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["stage"] == applied["transition"]["stage_to"]
    assert (
        _main(
            [
                "approve",
                *sv,
                "--to",
                "methodology_review",
                "--report-id",
                rid,
                "--actor",
                "ai:claude",
                "--reason",
                "ai approves",
            ]
        )
        == 1
    )
    assert "AI" in capsys.readouterr().err
    assert _main(["permissions", *sv]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert _main(["paper-evidence", *sv]) == 1
    capsys.readouterr()

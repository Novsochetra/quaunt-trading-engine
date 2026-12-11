"""Stored backtest runs, parameter search, candidates, reports, signals, loader and CLI (DB).

Market data here is SYNTHETIC, written into a temporary DatasetStore under Engine 01's dataset
naming so the real ``quantlab.market.loader`` path is exercised."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest

from quantlab.cli import main
from quantlab.common.datasets import DatasetStore
from quantlab.contracts import to_payload
from quantlab.market.candles import CANDLE_SCHEMA_VERSION, resample_candles
from quantlab.strategy import cli, registry
from quantlab.strategy.base import PositionView
from quantlab.strategy.candidates import create_candidate, rank_score
from quantlab.strategy.data import StrategyData, load_strategy_data
from quantlab.strategy.report import render_report
from quantlab.strategy.runs import (
    BacktestRunFailedError,
    build_request,
    execute,
    get_run,
    load_equity,
    load_trade_outcomes,
)
from quantlab.strategy.search import (
    adopt_parameters,
    parameter_trial_count,
    random_points,
    run_search,
)
from quantlab.strategy.signals import latest_signal, store_signal
from tests.strategy.conftest import make_spec
from tests.strategy.synthetic import START, synthetic_candles, synthetic_funding

pytestmark = pytest.mark.integration
ACTOR = "human:tester"
N = 1800
S, E = START + timedelta(days=20), START + timedelta(hours=N)


def _write_market(conn: psycopg.Connection[Any], store: DatasetStore) -> None:
    c = synthetic_candles(N, seed=9)
    inst = "binance:usdm_perp:BTCUSDT"
    for tf, raw in (("1h", c), ("4h", resample_candles(c, "1h", "4h"))):
        frame = raw
        if tf == "4h":
            frame = raw.with_columns(
                source=c["source"][: frame.height],
                source_uri=c["source_uri"][: frame.height],
                ingested_at=frame["close_time"],
            )
        store.write(
            conn,
            dataset_id=f"candles.binance.usdm_perp.BTCUSDT.{tf}",
            dataset_kind="candles",
            layer="normalized",
            frame=frame,
            schema_version=CANDLE_SCHEMA_VERSION,
            sort_by=["open_time"],
            time_column="open_time",
            instrument_id=inst,
            timeframe=tf,
        )
    store.write(
        conn,
        dataset_id="funding_rates.binance.usdm_perp.BTCUSDT",
        dataset_kind="funding_rates",
        layer="normalized",
        frame=synthetic_funding(c),
        schema_version="funding_rates/1",
        sort_by=["funding_time"],
        time_column="funding_time",
        instrument_id=inst,
    )


@pytest.fixture
def env(
    tdb: psycopg.Connection[Any], store: DatasetStore
) -> tuple[psycopg.Connection[Any], DatasetStore, StrategyData]:
    _write_market(tdb, store)
    spec = make_spec("BTC-003", strategy_id="TST-001")  # no regime constraints: Engine 04 labels
    registry.register(tdb, spec, ACTOR)  # are 'unknown' during its long warm-up on short data
    data = load_strategy_data(tdb, store, spec, end=E)
    return tdb, store, data


def test_loader_integration_records_dataset_refs(
    env: tuple[Any, DatasetStore, StrategyData],
) -> None:
    _, _, data = env
    ids = {r["dataset_id"] for r in data.dataset_refs}
    assert {
        "candles.binance.usdm_perp.BTCUSDT.1h",
        "candles.binance.usdm_perp.BTCUSDT.4h",
        "funding_rates.binance.usdm_perp.BTCUSDT",
    } <= ids
    assert data.candles["close_time"].max() <= E  # type: ignore[operator]
    # regime labels from Engine 04 if available, otherwise an explicit unavailability note
    assert data.regime is not None or any(u.startswith("regime") for u in data.unavailable)


def test_execute_stores_run_artifacts_and_signals(
    env: tuple[Any, DatasetStore, StrategyData],
) -> None:
    conn, store, data = env
    spec = registry.require_spec(conn, "TST-001", "1.0.0")
    off = [
        {
            "name": "exit_bars",
            "value": 12,
            "rationale": "test override is recorded",
            "research_ref": None,
        }
    ]
    req = build_request(spec, data, S, E, engine="event_driven", overrides=off, random_seed=1)
    run = execute(conn, store, req, data=data, actor=ACTOR)
    row = get_run(conn, run.run_id)
    assert row is not None and row["status"] == "completed"
    assert row["datasets"] == data.dataset_refs and row["params_hash"] == run.result.params_hash
    assert row["metrics"]["trade_count"] == len(run.result.trades) > 0
    assert row["cost_assumptions"]["slippage_params"]["vol_coeff"] == 0.02
    eq = load_equity(store, row)
    assert eq is not None and eq.height == run.result.equity.height
    outs = load_trade_outcomes(store, row)
    assert len(outs) == len(run.result.trades) and all(o.mode == "backtest" for o in outs)
    n = conn.execute(
        "SELECT count(*) AS n FROM strategy_signals WHERE backtest_run_id=%s", (run.run_id,)
    ).fetchone()
    assert n is not None and n["n"] == len(run.result.decisions)
    # re-running the same request reproduces the metrics exactly
    again = execute(conn, store, req, data=data, actor=ACTOR)
    assert again.result.metrics == run.result.metrics
    # load from DB without a data object (pinned dataset versions)
    third = execute(conn, store, req, actor=ACTOR, store_artifacts=False)
    assert third.result.metrics == run.result.metrics


def test_failed_run_is_recorded(env: tuple[Any, DatasetStore, StrategyData]) -> None:
    conn, store, data = env
    spec = registry.require_spec(conn, "TST-001", "1.0.0")
    req = build_request(spec, data, E + timedelta(days=1), E + timedelta(days=2))
    with pytest.raises(BacktestRunFailedError) as ei:
        execute(conn, store, req, data=data, actor=ACTOR)
    row = get_run(conn, ei.value.run_id)
    assert row is not None and row["status"] == "failed" and "fewer than 2" in row["error"]


def test_param_search_records_every_trial_and_never_adopts(
    env: tuple[Any, DatasetStore, StrategyData],
) -> None:
    conn, store, data = env
    spec = registry.require_spec(conn, "TST-001", "1.0.0")
    before = parameter_trial_count(conn, "TST-001")
    space = {"atr_stop_mult": [1.5, 2.0, 3.0], "entry_bars": [20, 40]}
    s = run_search(conn, store, spec, space, S, E, method="grid", data=data, actor=ACTOR)
    assert len(s.trials) == 6 and all(t.status == "completed" for t in s.trials)
    rows = conn.execute(
        "SELECT count(*) AS n FROM parameter_trials WHERE search_id=%s", (s.search_id,)
    ).fetchone()
    assert rows is not None and rows["n"] == 6
    after = parameter_trial_count(conn, "TST-001")
    assert after >= 6 and after >= before
    # no automatic adoption: still a single version with the original parameters
    assert [v["version"] for v in registry.list_versions(conn, "TST-001")] == ["1.0.0"]
    pts1, pts2 = random_points(space, 4, seed=42), random_points(space, 4, seed=42)
    assert pts1 == pts2 and len({tuple(sorted(p.items())) for p in pts1}) == 4
    with pytest.raises(ValueError):
        run_search(conn, store, spec, space, S, E, method="random", data=data)
    best = s.ranked()[0]
    new = adopt_parameters(
        conn,
        "TST-001",
        "1.0.0",
        "1.1.0",
        best.params,
        "explicit adoption for test",
        ACTOR,
        s.search_id,
    )
    changed = {p.name: p for p in new.parameters if p.name in best.params}
    assert all(p.research_ref == f"parameter_search:{s.search_id}" for p in changed.values())
    assert all("multiple-testing" in p.rationale for p in changed.values())


def test_candidate_report_and_signal_storage(env: tuple[Any, DatasetStore, StrategyData]) -> None:
    conn, store, data = env
    spec = registry.require_spec(conn, "TST-001", "1.0.0")
    run = execute(conn, store, build_request(spec, data, S, E), data=data, actor=ACTOR)
    cand = create_candidate(conn, "TST-001", "1.0.0", [run.run_id], notes="test", actor=ACTOR)
    p = to_payload(cand)
    assert p["requested_stage"] == "exploratory_backtest" and p["parameter_trials"] >= 1
    assert rank_score({"sharpe": 1.0}, 1, 2.0) == 1.0
    assert rank_score({"sharpe": 1.0}, 100, 4.0) == pytest.approx(
        1.0 - (2 * 4.605170186) ** 0.5 / 2
    )
    registry.reject_version(conn, "TST-001", "1.0.0", "test rejection", ACTOR)
    text = render_report(conn, strategy_id="TST-001")
    assert run.run_id in text and "Gross vs net" in text and "Rejected versions" in text
    assert "entry_bars" in text and cand.candidate_id in text
    sig = latest_signal(spec, data, PositionView(), E, mode="paper")
    assert store_signal(conn, sig) is True and store_signal(conn, sig) is False


def test_cli_end_to_end(
    env: tuple[Any, DatasetStore, StrategyData],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    conn, store, _ = env

    class _Conn:
        def __init__(self, c: Any) -> None:
            self._c = c

        def __getattr__(self, n: str) -> Any:
            return getattr(self._c, n)

        def commit(self) -> None:  # the test transaction is rolled back instead
            return None

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *a: object) -> None:
            return None

    monkeypatch.setattr(cli, "connect", lambda *_a, **_k: _Conn(conn))
    monkeypatch.setenv("QUANTLAB_DATA_DIR", str(store.data_dir))
    assert main(["strategy", "register", "--builtin", "BTC-004", "--actor", ACTOR]) == 0
    assert main(["strategy", "list"]) == 0
    assert (
        main(
            [
                "strategy",
                "backtest",
                "--strategy",
                "BTC-004",
                "--version",
                "1.0.0",
                "--start",
                S.isoformat(),
                "--end",
                E.isoformat(),
                "--engine",
                "event_driven",
                "--actor",
                ACTOR,
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    run_id = out[out.index('"run_id": "') + 11 :].split('"')[0]
    assert (
        main(
            [
                "strategy",
                "param-search",
                "--strategy",
                "BTC-004",
                "--version",
                "1.0.0",
                "--param",
                "lookback_bars=24,168",
                "--start",
                S.isoformat(),
                "--end",
                E.isoformat(),
            ]
        )
        == 0
    )
    assert (
        main(
            [
                "strategy",
                "candidate",
                "--strategy",
                "BTC-004",
                "--version",
                "1.0.0",
                "--runs",
                run_id,
                "--stage",
                "paper_trading",
            ]
        )
        == 1
    )  # refused: no self-approval
    assert (
        main(
            [
                "strategy",
                "candidate",
                "--strategy",
                "BTC-004",
                "--version",
                "1.0.0",
                "--runs",
                run_id,
            ]
        )
        == 0
    )
    report = tmp_path / "r.md"
    assert main(["strategy", "report", "--strategy", "BTC-004", "--out", str(report)]) == 0
    assert run_id in report.read_text()

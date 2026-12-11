"""Historical regime store, contract publication and the pipeline on a temp DB.

Datasets are SYNTHETIC candles written through the real DatasetStore into a temp data dir.
"""

from __future__ import annotations

import json
import os
import secrets
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import polars as pl
import psycopg
import pytest

from quantlab.cli import main
from quantlab.common.datasets import DatasetStore
from quantlab.common.db import connect, migrate
from quantlab.contracts import to_payload
from quantlab.contracts.generated.market_regime_schema import MarketRegime
from quantlab.regime import (
    RegimeConflictError,
    latest_regime,
    load_inputs,
    load_observations,
    load_transitions,
    run_classification,
)
from quantlab.regime.classify import model_spec
from quantlab.regime.features import REGIME_FEATURES
from quantlab.regime.statmodels import default_stat_config
from quantlab.regime.store import regime_id, register_model, store_observations
from tests.conftest import ADMIN_URL, _drop_database, _with_db
from tests.regime.synthetic import FAST_FEATURES, T0, synthetic_candles, synthetic_funding

pytestmark = pytest.mark.integration

PERP = "binance:usdm_perp:BTCUSDT"
N = 2000


def write_candles(
    conn: psycopg.Connection[Any],
    store: DatasetStore,
    candles: pl.DataFrame,
    instrument_id: str = PERP,
    tf: str = "1h",
) -> None:
    _, mt, sym = instrument_id.split(":")
    store.write(
        conn,
        dataset_id=f"candles.binance.{mt}.{sym}.{tf}",
        dataset_kind="candles",
        layer="normalized",
        frame=candles,
        schema_version="candles/1",
        sort_by=["open_time"],
        time_column="open_time",
        instrument_id=instrument_id,
        timeframe=tf,
    )


@pytest.fixture
def store(tmp_path: Path) -> DatasetStore:
    return DatasetStore(tmp_path / "data")


def classify_window(
    db: psycopg.Connection[Any],
    store: DatasetStore,
    model: str = "rules",
    start: datetime | None = None,
    end: datetime | None = None,
    **kw: Any,
) -> Any:
    return run_classification(
        db,
        store,
        PERP,
        "1h",
        model,
        start or T0 + timedelta(hours=600),
        end or T0 + timedelta(hours=N),
        now=T0 + timedelta(hours=N + 1),
        feature_config=FAST_FEATURES,
        **kw,
    )


def test_pipeline_stores_idempotently_and_publishes_contracts(
    db: psycopg.Connection[Any], store: DatasetStore
) -> None:
    write_candles(db, store, synthetic_candles(N, seed=4))
    first = classify_window(db, store)
    c = first.counts
    assert c["observations"] == N - 600 and c["observations_new"] == c["observations"]
    assert c["contracts_new"] == c["observations"] and c["transitions_new"] > 0
    again = classify_window(db, store)
    assert again.counts["observations_new"] == 0
    assert again.counts["transitions_new"] == 0 and again.counts["contracts_new"] == 0
    # contract per closed candle, feature_timestamp = close time of the last bar used
    spec = first.result.model
    row = first.window.row(-1, named=True)
    reg = latest_regime(db, PERP, "1h", spec.model_id)
    assert isinstance(reg, MarketRegime)
    payload = to_payload(reg)  # validates against the canonical JSON Schema
    assert payload["regime_id"] == regime_id(PERP, "1h", spec, row["close_time"])
    assert payload["feature_timestamp"] == row["close_time"].strftime("%Y-%m-%dT%H:%M:%SZ")
    assert payload["model"] == {
        "model_id": spec.model_id,
        "model_version": "1.0.0",
        "model_type": "rule_based",
    }
    assert payload["confidence_calibrated"] is False
    assert payload["liquidity_state"] == "unavailable"
    assert payload["derivatives_positioning"] == {
        "funding_rate_zscore": None,
        "open_interest_change_pct": None,
        "status": "unavailable",
    }
    names = {f["name"]: f for f in payload["features"]}
    assert (
        names["depth_1pct_quote"]["status"] == "unavailable"
        and names["depth_1pct_quote"]["value"] is None
    )
    assert names["trend_score_base"]["feature_ref"] == "regime_trend_score_base@1"
    assert payload["provenance"]["sources"][0]["ref"].startswith(
        "candles.binance.usdm_perp.BTCUSDT.1h@v"
    )
    # warm-up rows are stored as unknown with null confidence
    obs = load_observations(db, PERP, "1h", spec.model_id)
    assert obs.height == N - 600
    warm = obs.filter(pl.col("in_warmup"))
    assert (
        warm.height > 0
        and (warm["regime_label"] == "unknown").all()
        and warm["confidence"].null_count() == warm.height
    )
    # transitions match the detector, as-of filtering works
    tr = load_transitions(db, PERP, "1h", spec.model_id)
    assert tr.height == c["transitions_new"]
    cut = T0 + timedelta(hours=1500)
    assert load_observations(db, PERP, "1h", spec.model_id, as_of=cut)["close_time"].max() == cut
    assert latest_regime(db, PERP, "1h", spec.model_id, as_of=cut).feature_timestamp == cut  # type: ignore[union-attr]
    runs = db.execute(
        "SELECT status, observations_new FROM regime_runs ORDER BY started_at, observations_new DESC"
    ).fetchall()
    assert [r["status"] for r in runs] == ["succeeded", "succeeded"]


def test_appending_data_does_not_rewrite_history(
    db: psycopg.Connection[Any], store: DatasetStore
) -> None:
    full = synthetic_candles(N, seed=8)
    write_candles(db, store, full.filter(pl.col("open_time") < T0 + timedelta(hours=1500)))
    a = classify_window(db, store, end=T0 + timedelta(hours=1500))
    write_candles(db, store, full)  # new dataset version with 500 more bars
    b = classify_window(db, store)  # recomputes [600, 2000): no conflict with stored rows
    assert b.counts["observations_new"] == N - 1500
    old = a.window.select("close_time", "regime_label", "confidence")
    new = b.window.filter(pl.col("open_time") < T0 + timedelta(hours=1500)).select(
        "close_time", "regime_label", "confidence"
    )
    assert old.equals(new)


def test_changed_history_is_rejected(db: psycopg.Connection[Any], store: DatasetStore) -> None:
    write_candles(db, store, synthetic_candles(N, seed=9))
    run = classify_window(db, store, publish=False)
    tampered = run.window.head(5).with_columns(
        pl.lit("bullish_low_vol").alias("regime_label"), pl.lit(0.9).alias("confidence")
    )
    with pytest.raises(RegimeConflictError):
        store_observations(
            db,
            tampered,
            instrument_id=PERP,
            timeframe="1h",
            model=run.result.model,
            run_id="rrun_x",
            classified_at=T0,
        )


def test_model_registry_is_immutable(db: psycopg.Connection[Any]) -> None:
    spec = model_spec("rules")
    refs = [f.ref for f in REGIME_FEATURES.values()]
    register_model(db, spec, refs)
    assert register_model(db, spec, refs) is False
    with pytest.raises(RegimeConflictError):
        register_model(db, replace(spec, params={"different": True}), refs)


def test_append_only_tables(db: psycopg.Connection[Any], store: DatasetStore) -> None:
    write_candles(db, store, synthetic_candles(N, seed=10))
    classify_window(db, store, publish=False)
    with pytest.raises(psycopg.errors.RaiseException), db.transaction():
        db.execute("UPDATE regime_observations SET regime_label='unknown'")
    with pytest.raises(psycopg.errors.RaiseException), db.transaction():
        db.execute("DELETE FROM regime_transitions")


def test_hmm_run_with_derivatives(db: psycopg.Connection[Any], store: DatasetStore) -> None:
    write_candles(db, store, synthetic_candles(N, seed=12))
    store.write(
        db,
        dataset_id="funding_rates.binance.usdm_perp.BTCUSDT",
        dataset_kind="funding_rates",
        layer="normalized",
        frame=synthetic_funding(T0, N // 8 + 1),
        schema_version="funding_rates/1",
        sort_by=["funding_time"],
        time_column="funding_time",
        instrument_id=PERP,
    )
    inputs = load_inputs(db, store, PERP, "1h", end=T0 + timedelta(hours=N))
    assert "open_interest" in inputs.unavailable and "book_depth" in inputs.unavailable
    assert inputs.funding is not None and inputs.context is None  # 4h resampled
    cfg = default_stat_config(
        "hmm", train_bars=600, min_train_rows=400, refit_every=200, max_iter=30
    )
    run = classify_window(db, store, "hmm", inputs=inputs, stat_config=cfg)
    known = run.window.filter(pl.col("regime_label") != "unknown")
    assert known.height > 0
    reg = latest_regime(db, PERP, "1h", run.result.model.model_id)
    assert reg is not None
    assert reg.model.model_type == "hmm" and reg.confidence_calibrated is False
    assert reg.derivatives_positioning.status == "derived"
    assert reg.derivatives_positioning.open_interest_change_pct is None
    assert reg.provenance.notes is not None and "posterior probability" in reg.provenance.notes


# -- CLI (own isolated database: the CLI commits) ------------------------------------------------
@pytest.fixture(scope="module")
def cli_env(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[str, Path]]:
    if os.environ.get("QUANTLAB_SKIP_DB_TESTS") == "1":
        pytest.skip("QUANTLAB_SKIP_DB_TESTS=1 set explicitly")
    name = f"quantlab_t_regime_{secrets.token_hex(5)}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    url = _with_db(ADMIN_URL, name)
    data_dir = tmp_path_factory.mktemp("regime_cli_data")
    try:
        migrate(url)
        with connect(url) as conn:
            write_candles(conn, DatasetStore(data_dir), synthetic_candles(2600, seed=13))
            conn.commit()
        yield url, data_dir
    finally:
        _drop_database(name)


def test_cli_commands(
    cli_env: tuple[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    url, data_dir = cli_env
    monkeypatch.setenv("QUANTLAB_DATABASE_URL", url)
    monkeypatch.setenv("QUANTLAB_DATA_DIR", str(data_dir))
    assert (
        main(
            [
                "regime",
                "classify",
                "--model",
                "rules",
                "--start",
                "2023-04-01",
                "--end",
                "2023-04-15",
            ]
        )
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    assert out["model"]["model_id"] == "regime_rules" and out["rows"] == 14 * 24
    assert out["counts"]["observations_new"] == 14 * 24
    assert main(["regime", "latest", "--stored"]) == 0
    latest = json.loads(capsys.readouterr().out)
    assert latest["feature_timestamp"] == "2023-04-15T00:00:00Z"
    assert main(["regime", "latest"]) == 0  # classify + publish the latest closed candle
    latest = json.loads(capsys.readouterr().out)
    assert latest["feature_timestamp"] == (T0 + timedelta(hours=2600)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    report = tmp_path / "stats.json"
    assert main(["regime", "stats", "--output", str(report)]) == 0
    stats = json.loads(report.read_text())
    assert stats["rows"] == 14 * 24 + 1 and "forward_stats" in stats
    cmp_path = tmp_path / "cmp.json"
    assert (
        main(
            [
                "regime",
                "compare-models",
                "--models",
                "rules,kmeans",
                "--start",
                "2023-04-01",
                "--output",
                str(cmp_path),
            ]
        )
        == 0
    )
    capsys.readouterr()
    cmp = json.loads(cmp_path.read_text())
    assert set(cmp["comparison"]["models"]) == {"rules", "kmeans"}
    assert main(["regime", "compare-models", "--models", "rules,svm", "--start", "2023-04-01"]) == 2
    assert main(["regime", "stats", "--model", "hmm"]) == 1


def test_late_optional_data_does_not_conflict(
    db: psycopg.Connection[Any], store: DatasetStore
) -> None:
    """Funding published after a first classification is not back-filled and does not conflict."""
    write_candles(db, store, synthetic_candles(N, seed=14))
    first = classify_window(db, store)
    assert first.window["funding_rate"].null_count() == first.window.height
    store.write(
        db,
        dataset_id="funding_rates.binance.usdm_perp.BTCUSDT",
        dataset_kind="funding_rates",
        layer="normalized",
        frame=synthetic_funding(T0, N // 8 + 1),
        schema_version="funding_rates/1",
        sort_by=["funding_time"],
        time_column="funding_time",
        instrument_id=PERP,
    )
    again = classify_window(db, store)
    assert again.window["funding_rate"].null_count() < again.window.height
    assert again.counts["observations_new"] == 0
    stored = load_observations(db, PERP, "1h", first.result.model.model_id)
    assert stored["funding_rate"].null_count() == stored.height  # first-classified values kept

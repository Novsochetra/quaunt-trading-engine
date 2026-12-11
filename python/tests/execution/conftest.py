"""Fixtures for Engine 07 tests.

The execution engine and the paper venue COMMIT (they hold their own autocommit connections, as
in production), so these tests run against a dedicated, freshly migrated temporary database for
the execution test package (never the dev DB); every test uses its own session label or strategy
id. All market data is SYNTHETIC (``tests/strategy/synthetic.py`` candles written as synthetic
datasets into a temporary data directory).

Permissions are obtained ONLY through Engine 06's lifecycle API (``run_validation`` +
``apply_report``) under a clearly labelled TEST-ONLY lenient gate policy and a TEST-ONLY risk
policy created by a synthetic human test actor - never by inserting permission rows by hand.

Timeline (synthetic clock, hours after 2024-01-01): validation in-sample 100-1600, out-of-sample
1600-2490, validation + approval to ``paper_trading`` at 2500 (paper permission valid 90 days),
paper trading from :data:`PAPER_START` (2501) on.
"""

from __future__ import annotations

import itertools
import os
import secrets
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest

from quantlab.common.config import Settings
from quantlab.common.datasets import DatasetStore
from quantlab.common.db import connect, migrate
from quantlab.contracts.generated.common_schema import Actor
from quantlab.contracts.generated.strategy_specification_schema import StrategySpecification
from quantlab.contracts.generated.trading_permission_schema import TradingPermission
from quantlab.risk import RiskPolicy, create_policy, disengage, read_kill_switch
from quantlab.strategy import registry
from quantlab.strategy.data import StrategyData, load_strategy_data
from quantlab.validation import lifecycle
from quantlab.validation.policy import REPORT_STAGES, GatePolicy, GateSpec
from quantlab.validation.runner import make_request
from quantlab.validation.store import run_validation
from quantlab.validation.walkforward import WalkForwardConfig
from tests.strategy.conftest import make_spec
from tests.strategy.synthetic import START as SYNTH_START
from tests.strategy.synthetic import synthetic_candles
from tests.validation.synthetic import write_datasets

ADMIN_URL = os.environ.get(
    "QUANTLAB_TEST_DATABASE_URL", "postgresql://quantlab:quantlab@localhost:5432/quantlab_test"
)
TEST_HUMAN = Actor(type="human", id="test-human-synthetic")
VALIDATION_SYSTEM = Actor(type="system", id="engine06.validation")
N_BARS = 3600


def hours(h: int) -> datetime:
    return SYNTH_START + timedelta(hours=h)


IS_W = (hours(100), hours(1600))
OOS_W = (hours(1600), hours(2490))
WF = WalkForwardConfig(500, 250, 250, 24)
T_VALIDATION = hours(2500)
PAPER_START = hours(2501)
PAPER_END = hours(3500)
TEST_ONLY_GATES = GatePolicy(
    policy_id="test_only_lenient_engine07",
    version=1,
    gates=(
        GateSpec(
            "min_trades",
            "is.trade_count",
            ">=",
            0,
            "exploratory_backtest",
            "evidence",
            "TEST-ONLY lenient gate policy (synthetic data) to exercise the paper workflow",
        ),
    ),
    sensitivity_factors=(0.5,),
    leakage_cuts=1,
)
_ids = itertools.count(1)


@pytest.fixture(scope="session")
def xdb_url() -> Iterator[str]:
    """A dedicated temporary database for Engine 07 tests (they commit)."""
    if os.environ.get("QUANTLAB_SKIP_DB_TESTS") == "1":
        pytest.skip("QUANTLAB_SKIP_DB_TESTS=1 set explicitly")
    name = f"quantlab_x_{secrets.token_hex(6)}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    base, _, _ = ADMIN_URL.rpartition("/")
    url = f"{base}/{name}"
    try:
        migrate(url)
        yield url
    finally:
        with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(scope="session")
def xstore(xdb_url: str, tmp_path_factory: pytest.TempPathFactory) -> DatasetStore:
    """SYNTHETIC candles (1h + 4h) and funding written as datasets into the temp DB/data dir."""
    store = DatasetStore(tmp_path_factory.mktemp("xdata"))
    with connect(xdb_url, autocommit=True) as conn, conn.transaction():
        write_datasets(conn, store, synthetic_candles(N_BARS, seed=11))
    return store


def risk_limits(**overrides: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "quote_asset": "USDT",
        "allowed_modes": ["paper"],
        "instruments": {
            "binance:usdm_perp:BTCUSDT": {
                "tick_size": "0.10",
                "lot_size": "0.001",
                "min_qty": "0.001",
                "max_qty": "100",
            }
        },
        "max_position_notional_quote": "1000000",
        "max_portfolio_exposure_quote": "1000000",
        "max_leverage": "10",
        "max_daily_loss_quote": "1000000",
        "drawdown_reduce_only_fraction": "0.9",
        "drawdown_halt_fraction": "0.95",
        "max_open_positions": 3,
        "max_order_notional_quote": "1000000",
        "max_price_deviation_fraction": "0.05",
        "require_stop_loss": True,
        "max_data_age_seconds": 120,
        "duplicate_window_seconds": 3600,
    }
    doc.update(overrides)
    return doc


@dataclass
class World:
    """One strategy version (+ TEST-ONLY risk policy, optional lifecycle-issued permission)."""

    url: str
    store: DatasetStore
    spec: StrategySpecification
    policy: RiskPolicy
    data: StrategyData
    data_dir: Path
    permission: TradingPermission | None = None

    def conn(self) -> psycopg.Connection[Any]:
        return connect(self.url, autocommit=True)

    def settings(self, **kw: Any) -> Settings:
        doc: dict[str, Any] = {
            "database_url": self.url,
            "data_dir": self.data_dir,
            "live_trading_enabled": False,
            "environment": "test",
            "anthropic_model": "none",
            "log_level": "INFO",
        }
        doc.update(kw)
        return Settings(**doc)


def make_world(
    url: str,
    store: DatasetStore,
    data_dir: Path,
    *,
    promote: bool,
    spec_changes: dict[str, Any] | None = None,
    **limit_overrides: Any,
) -> World:
    sid = f"XT-{next(_ids):03d}"  # ^[A-Z]{2,5}-\d{3}$; the database is fresh per test session
    spec = make_spec(strategy_id=sid, **(spec_changes or {}))
    pid = f"test_only_{sid.lower().replace('-', '_')}"
    with connect(url, autocommit=True) as conn, conn.transaction():
        registry.register(conn, spec, "human:test-human-synthetic")
        policy = create_policy(conn, pid, risk_limits(**limit_overrides), TEST_HUMAN, now=hours(0))
    with connect(url, autocommit=True) as conn:
        data = load_strategy_data(conn, store, spec)
    data_dir.mkdir(parents=True, exist_ok=True)
    w = World(url, store, spec, policy, data, data_dir)
    if promote:
        w.permission = promote_to_paper(w)
    return w


def promote_to_paper(w: World) -> TradingPermission:
    """Drive Engine 06's lifecycle exploratory_backtest -> ... -> paper_trading with TEST-ONLY
    lenient gates; the paper permission is issued by ``apply_report`` itself."""
    perm = None
    with w.conn() as conn:
        refs = load_strategy_data(conn, w.store, w.spec, end=OOS_W[1]).dataset_refs
        for k, stage in enumerate(REPORT_STAGES):
            with conn.transaction():
                req = make_request(
                    w.spec, refs, stage, IS_W, OOS_W, walk_forward=WF, now=T_VALIDATION
                )
                out = run_validation(
                    conn,
                    w.store,
                    req,
                    policy=TEST_ONLY_GATES,
                    actor=VALIDATION_SYSTEM,
                    now=T_VALIDATION,
                )
                assert out.report.decision == "pass", out.report.gates
                t = lifecycle.apply_report(
                    conn,
                    out.report.report_id,
                    actor=VALIDATION_SYSTEM,
                    gate_policy=TEST_ONLY_GATES,
                    risk_policy=(w.policy.policy_id, w.policy.version)
                    if stage == "paper_trading"
                    else None,
                    now=T_VALIDATION + timedelta(minutes=k),
                )
                perm = t.permission
    assert perm is not None and perm.mode == "paper"
    return perm


@pytest.fixture(scope="session")
def promoted(
    xdb_url: str, xstore: DatasetStore, tmp_path_factory: pytest.TempPathFactory
) -> World:
    """A strategy version holding a lifecycle-issued (TEST-ONLY) paper permission. Tests share
    it and isolate themselves with distinct session labels."""
    return make_world(xdb_url, xstore, tmp_path_factory.mktemp("ks"), promote=True)


@dataclass
class ReferenceRun:
    world: World
    summary: Any  # RunSummary
    start: datetime
    end: datetime


@pytest.fixture(scope="session")
def reference_run(promoted: World) -> ReferenceRun:
    """One uninterrupted paper replay PAPER_START..PAPER_END (shared by read-only tests)."""
    from quantlab.execution.service import paper_run  # noqa: PLC0415

    summary = paper_run(
        promoted.url,
        promoted.spec,
        promoted.data,
        PAPER_START,
        PAPER_END,
        settings=promoted.settings(),
        data_dir=promoted.data_dir,
        capital=Decimal(100_000),
        latency_ms=500,
        label="reference",
    )
    return ReferenceRun(promoted, summary, PAPER_START, PAPER_END)


@pytest.fixture
def fresh(xdb_url: str, xstore: DatasetStore, tmp_path: Path) -> World:
    """A newly registered strategy version WITHOUT any permission."""
    return make_world(xdb_url, xstore, tmp_path / "data", promote=False)


@pytest.fixture
def fresh_promoted(xdb_url: str, xstore: DatasetStore, tmp_path: Path) -> World:
    """A newly registered strategy version promoted to paper_trading (for tests that change
    its permission state, e.g. revocation)."""
    return make_world(xdb_url, xstore, tmp_path / "data", promote=True)


@pytest.fixture(autouse=True)
def _kill_switch_cleanup(request: pytest.FixtureRequest) -> Iterator[None]:
    """The kill switch is global state: never leave it engaged for the next test."""
    yield
    if "xdb_url" not in request.fixturenames:
        return
    url = request.getfixturevalue("xdb_url")
    with connect(url, autocommit=True) as conn:
        if read_kill_switch(conn, Path("/nonexistent-ql-kill-switch-dir")).engaged:
            with conn.transaction():
                disengage(conn, TEST_HUMAN, "test cleanup")


def label() -> str:
    return f"t{secrets.token_hex(4)}"

"""Live mode is unreachable by default; paper/live separation; secrets never logged.

No network is used: the Binance adapter is only ever constructed with an in-process
``httpx.MockTransport``, and the API keys below are obviously fake placeholders.
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest

from quantlab.common.config import Settings, load_settings
from quantlab.common.log import JsonFormatter
from quantlab.execution import journal
from quantlab.execution.live import (
    BinanceUsdmExchange,
    LiveTradingNotAuthorizedError,
    sign_query,
)
from quantlab.execution.orders import OrderManager
from quantlab.execution.paper import PaperExchange
from quantlab.execution.permissions import PermissionGrant, find_permission
from quantlab.execution.service import new_session
from quantlab.execution.venue import OrderIntent, VenueError
from quantlab.sim import BTCUSDT_PERP, CostModel
from tests.execution.conftest import PAPER_START, ReferenceRun, World, label
from tests.risk.factories import NOW, make_approval, make_permission

FAKE_KEY = "FAKE-TEST-KEY-not-a-real-binance-key-0000"
FAKE_SECRET = "FAKE-TEST-SECRET-not-a-real-binance-secret-1111"


def _settings(live: bool, keys: bool) -> Settings:
    return Settings(
        database_url="postgresql://unused",
        data_dir=Path("/nonexistent"),
        live_trading_enabled=live,
        environment="test",
        anthropic_model="none",
        log_level="INFO",
        _secrets={"BINANCE_API_KEY": FAKE_KEY, "BINANCE_API_SECRET": FAKE_SECRET} if keys else {},
    )


def _live_grant(human: bool = True) -> PermissionGrant:
    approval = make_approval(stage_from="human_approval", stage_to="controlled_live_eligible")
    if not human:  # the contract schema itself forbids a non-human live approval
        approval = approval.model_copy(
            update={"approver": approval.approver.model_copy(update={"type": "system"})}
        )
    return PermissionGrant(make_permission(mode="live"), approval)


def _adapter(settings: Settings, grant: PermissionGrant | None, **kw: Any) -> BinanceUsdmExchange:
    return BinanceUsdmExchange(
        settings,
        grant,
        strategy_id="synthetic_trend",
        strategy_version="1.0.0",
        instrument_id=BTCUSDT_PERP.instrument_id,
        now=NOW,
        **kw,
    )


def test_live_is_unreachable_by_default() -> None:
    assert load_settings().live_trading_enabled is False or pytest.skip("flag set in env")
    cases = [
        (_settings(False, True), _live_grant(), "QUANTLAB_LIVE_TRADING_ENABLED"),
        (_settings(True, True), None, "no live TradingPermission"),
        (
            _settings(True, True),
            PermissionGrant(make_permission(), make_approval()),  # a PAPER permission
            "mode paper != live",
        ),
        (_settings(True, True), _live_grant(human=False), "human"),
        (
            _settings(True, True),
            PermissionGrant(
                make_permission(
                    mode="live", revoked=True, revoked_at="2026-12-11T00:00:00Z", revoked_reason="x"
                ),
                _live_grant().approval,
            ),
            "revoked",
        ),
        (_settings(True, False), _live_grant(), "BINANCE_API_KEY"),
    ]
    for settings, grant, why in cases:
        with pytest.raises(LiveTradingNotAuthorizedError, match=why):
            _adapter(settings, grant, client=httpx.Client(transport=_refuse_all()))


def _refuse_all() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"no request may be sent: {request.url}")

    return httpx.MockTransport(handler)


def test_signature_matches_binance_documentation_vector() -> None:
    # Example from the Binance API documentation (SIGNED endpoint security); public test values.
    secret = "NhqPtmdSJYdKjVHjA7PZj4Mge3R5YNiP1e3UZjInClVN65XAbvqqM6A7H5fATj0j"
    query = (
        "symbol=LTCBTC&side=BUY&type=LIMIT&timeInForce=GTC&quantity=1&price=0.1"
        "&recvWindow=5000&timestamp=1499827319559"
    )
    assert sign_query(secret, query) == (
        "c8db56825ae71d6d79447849e617115f4a920fa2acdcab2b053c4b2838bd6b71"
    )


def test_live_adapter_never_leaks_keys(caplog: pytest.LogCaptureFixture) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(400, json={"code": -2019, "msg": "Margin is insufficient."})

    ex = _adapter(
        _settings(True, True),
        _live_grant(),
        client=httpx.Client(
            base_url="https://mock.invalid", transport=httpx.MockTransport(handler)
        ),
        clock_ms=lambda: 1_700_000_000_000,
    )
    intent = OrderIntent(
        client_order_id="qltest",
        instrument_id=BTCUSDT_PERP.instrument_id,
        side="buy",
        quantity=Decimal("0.010"),
        order_type="market",
        reduce_only=False,
        purpose="entry",
        submitted_at=NOW,
    )
    with caplog.at_level(logging.DEBUG), pytest.raises(VenueError) as err:
        ex.submit(intent)
    req = seen[0]
    assert req.headers["X-MBX-APIKEY"] == FAKE_KEY  # sent only in the header to the venue
    q = req.url.query.decode()
    assert "signature=" in q and "newClientOrderId=qltest" in q and FAKE_SECRET not in q
    for text in (repr(ex), str(err.value), caplog.text, repr(vars(ex))):
        assert FAKE_KEY not in text and FAKE_SECRET not in text
    with pytest.raises(VenueError, match="brackets"):
        ex.submit(intent.__class__(**{**intent.__dict__, "stop_distance": Decimal(100)}))


def test_settings_and_json_logs_redact_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BINANCE_API_KEY", FAKE_KEY)
    monkeypatch.setenv("BINANCE_API_SECRET", FAKE_SECRET)
    s = load_settings()
    assert s.secret("BINANCE_API_SECRET") == FAKE_SECRET
    assert FAKE_SECRET not in repr(s) and FAKE_KEY not in repr(s)
    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "evt", None, None)
    rec.fields = {"api_key": FAKE_KEY, "binance_api_secret": FAKE_SECRET}  # type: ignore[attr-defined]
    out = JsonFormatter().format(rec)
    assert FAKE_KEY not in out and FAKE_SECRET not in out


@pytest.mark.integration
def test_paper_run_never_logs_or_stores_secrets(
    promoted: World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    from quantlab.execution.service import paper_run  # noqa: PLC0415

    monkeypatch.setenv("BINANCE_API_KEY", FAKE_KEY)
    monkeypatch.setenv("BINANCE_API_SECRET", FAKE_SECRET)
    settings = load_settings()
    settings = Settings(
        **{**settings.__dict__, "database_url": promoted.url, "data_dir": promoted.data_dir}
    )
    with caplog.at_level(logging.DEBUG):
        s = paper_run(
            promoted.url,
            promoted.spec,
            promoted.data,
            PAPER_START,
            PAPER_START + timedelta(hours=150),
            settings=settings,
            data_dir=promoted.data_dir,
            label=label(),
        )
    out, err = capfd.readouterr()
    logs = caplog.text + json.dumps([r.__dict__ for r in caplog.records], default=str)
    for text in (out, err, logs):
        assert FAKE_KEY not in text and FAKE_SECRET not in text
    with psycopg.connect(promoted.url) as conn:
        for table in ("execution_events", "execution_sessions", "audit_logs", "contract_records"):
            n = conn.execute(
                f"SELECT count(*) FROM {table} WHERE row_to_json({table})::text LIKE %s",
                (f"%{FAKE_SECRET[:20]}%",),
            ).fetchone()
            assert n == (0,), table
    assert s.cycles


# ------------------------------------------------------------------ paper / live separation
def test_paper_venue_cannot_serve_a_live_session() -> None:
    venue = PaperExchange(
        "postgresql://unused",
        "acct",
        BTCUSDT_PERP,
        CostModel(5.0, 2.0, "fixed_bps", 2.0, True),
        Decimal(1000),
    )
    from tests.strategy.conftest import make_spec  # noqa: PLC0415

    live_session = new_session(
        make_spec(strategy_id="XT-950"),
        "h",
        kind="forward",
        capital=Decimal(1000),
        latency_ms=0,
        label="x",
        window_start=NOW,
        window_end=None,
    )
    live_session = live_session.__class__(**{**live_session.__dict__, "mode": "live"})
    with pytest.raises(ValueError, match="paper venue cannot serve a live session"):
        OrderManager(None, venue, live_session)  # type: ignore[arg-type]


@pytest.mark.integration
def test_paper_permission_cannot_place_live_orders(reference_run: ReferenceRun) -> None:
    w, s = reference_run.world, reference_run.summary.session
    with w.conn() as conn:
        # the only permission is a paper one: no live permission is found for this version
        assert (
            find_permission(conn, w.spec.strategy_id, w.spec.version, "live", w.spec.instrument)
            is None
        )
        assert find_permission(conn, w.spec.strategy_id, w.spec.version, "paper", w.spec.instrument)
        order = next(o for o in journal.session_orders(conn, s.session_id) if o.purpose == "entry")
        # a "live" order for a paper request/session is impossible: the insert trigger finds no
        # live permission (and the composite (id, mode) foreign keys would refuse it as well)
        with (
            # trigger wording since migration 0702 (reduce-only wind-down): still a refusal for
            # want of a valid live permission
            pytest.raises(
                psycopg.errors.RaiseException,
                match=r"no valid \(or, for reduce-only, no granted\) live TradingPermission",
            ),
            conn.transaction(),
        ):
            journal.insert_order(
                conn,
                order_id="ord_live_forged",
                client_order_id="qllive000000000000000000000000",
                request_id=order.request_id,
                session_id=s.session_id,
                mode="live",
                purpose="exit",
                side="sell",
                order_type="market",
                quantity=order.quantity,
                reduce_only=True,
                at=order.created_at,
            )
        # live sessions can never be historical replays
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
            conn.execute(
                """INSERT INTO execution_sessions (session_id, strategy_id, strategy_version,
                       mode, kind, instrument_id, timeframe, venue_account_id, initial_capital,
                       latency_ms, params_hash, config, window_start, status, created_by)
                   SELECT 'xs_live_replay', strategy_id, strategy_version, 'live', 'replay',
                          instrument_id, timeframe, 'acct', initial_capital, latency_ms,
                          params_hash, config, window_start, 'active', 'test'
                   FROM execution_sessions WHERE session_id=%s""",
                (s.session_id,),
            )

import json
import logging

from quantlab.common.config import load_settings
from quantlab.common.hashing import deterministic_id, sha256_json
from quantlab.common.log import JsonFormatter, redact


def test_live_trading_disabled_by_default(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("QUANTLAB_LIVE_TRADING_ENABLED", raising=False)
    assert load_settings().live_trading_enabled is False
    monkeypatch.setenv("QUANTLAB_LIVE_TRADING_ENABLED", "yes")
    assert load_settings().live_trading_enabled is False  # only the exact string "true" enables


def test_secrets_not_in_repr(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-supersecretvalue123")
    s = load_settings()
    assert s.secret("ANTHROPIC_API_KEY") == "sk-ant-supersecretvalue123"
    assert "supersecret" not in repr(s)


def test_redaction() -> None:
    out = redact(
        {"api_key": "abc", "nested": {"Authorization": "Bearer x"}, "msg": "key sk-ant-abcdefghijk"}
    )
    assert out["api_key"] == "***REDACTED***"
    assert out["nested"]["Authorization"] == "***REDACTED***"
    assert "sk-ant-abcdefghijk" not in out["msg"]
    rec = logging.LogRecord("x", logging.INFO, "f", 1, "db postgresql://u:pw@h/db", None, None)
    assert "pw@" not in json.loads(JsonFormatter().format(rec))["msg"]


def test_hashing_deterministic() -> None:
    assert sha256_json({"b": 1, "a": 2}) == sha256_json({"a": 2, "b": 1})
    assert deterministic_id("ds", "a", 1) == deterministic_id("ds", "a", 1)
    assert deterministic_id("ds", "a", 1) != deterministic_id("ds", "a", 2)

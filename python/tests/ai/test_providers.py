"""Provider abstraction tests. No network: the Anthropic SDK client is replaced by a stub."""

from __future__ import annotations

import io
import json
import logging
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from quantlab.ai.providers import (
    AnthropicProvider,
    FakeProvider,
    LLMRequest,
    ProviderError,
    ProviderNotConfiguredError,
    ProviderRefusalError,
    api_schema,
)
from quantlab.common.config import load_settings
from quantlab.common.log import JsonFormatter

FAKE_KEY = "sk-ant-api03-SYNTHETICtestkeyDoNotUse0123456789"
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "score"],
    "properties": {
        "title": {"type": "string", "minLength": 1},
        "score": {"type": "number", "minimum": 0, "maximum": 1},
    },
}


class StubMessages:
    def __init__(self, message: Any, calls: list[dict[str, Any]]) -> None:
        self._message = message
        self._calls = calls

    def create(self, **kwargs: Any) -> Any:
        self._calls.append(kwargs)
        if isinstance(self._message, Exception):
            raise self._message
        return self._message


class StubClient:
    def __init__(self, message: Any) -> None:
        self.calls: list[dict[str, Any]] = []
        self.init_kwargs: dict[str, Any] = {}
        self.messages = StubMessages(message, self.calls)
        self.beta = SimpleNamespace(messages=StubMessages(message, self.calls))


def message(text: str, stop_reason: str = "end_turn") -> SimpleNamespace:
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=text)],
        stop_reason=stop_reason,
        usage=SimpleNamespace(input_tokens=120, output_tokens=34),
        model="claude-opus-5-5",
        _request_id="req_synthetic",
    )


def provider_with(msg: Any, **kwargs: Any) -> tuple[AnthropicProvider, StubClient]:
    stub = StubClient(msg)

    def factory(**init: Any) -> StubClient:
        stub.init_kwargs = init
        return stub

    return AnthropicProvider(
        model_id="claude-opus-5-5", api_key=FAKE_KEY, client_factory=factory, **kwargs
    ), stub


REQ = LLMRequest(system="sys", user="usr", output_schema=SCHEMA, task="other")


def test_missing_api_key_raises_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(ProviderNotConfiguredError, match="ANTHROPIC_API_KEY"):
        AnthropicProvider.from_settings(load_settings())


def test_model_and_key_come_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    monkeypatch.setenv("QUANTLAB_ANTHROPIC_MODEL", "claude-opus-5-5")
    p = AnthropicProvider.from_settings(load_settings())
    assert p.model == "claude-opus-5-5"
    assert FAKE_KEY not in repr(p)


def test_default_model_is_opus_5_5(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QUANTLAB_ANTHROPIC_MODEL", raising=False)
    assert load_settings().anthropic_model == "claude-opus-5-5"


def test_structured_request_and_usage_captured() -> None:
    p, stub = provider_with(message('{"title": "x", "score": 0.5}'))
    resp = p.complete(REQ)
    assert resp.output == {"title": "x", "score": 0.5}
    assert (resp.input_tokens, resp.output_tokens) == (120, 34)
    assert resp.request_id == "req_synthetic"
    assert stub.init_kwargs["timeout"] == p.timeout_s
    assert stub.init_kwargs["max_retries"] == 2
    call = stub.calls[0]
    assert call["model"] == "claude-opus-5-5"
    fmt = call["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    # unsupported constraints stripped for the API, property named 'title' kept
    assert "title" in fmt["schema"]["properties"]
    assert "minimum" not in fmt["schema"]["properties"]["score"]
    assert call["fallbacks"] == "default"
    assert "thinking" not in call  # Opus 5.5: adaptive thinking is always on


def test_fallback_disabled_uses_plain_endpoint() -> None:
    p, stub = provider_with(message("{}"), use_refusal_fallback=False)
    p.complete(REQ)
    assert "fallbacks" not in stub.calls[0]


def test_refusal_and_truncation_raise() -> None:
    p, _ = provider_with(message("", stop_reason="refusal"))
    with pytest.raises(ProviderRefusalError):
        p.complete(REQ)
    p2, _ = provider_with(message('{"title": "x"', stop_reason="max_tokens"))
    with pytest.raises(ProviderError):
        p2.complete(REQ)


def test_malformed_json_yields_no_output() -> None:
    p, _ = provider_with(message("not json"))
    resp = p.complete(REQ)
    assert resp.output is None and resp.raw_text == "not json"


def test_sdk_error_wrapped_and_key_never_logged() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.addHandler(handler)
    old = root.level
    root.setLevel(logging.INFO)
    try:
        p, _ = provider_with(RuntimeError(f"boom with {FAKE_KEY}"))
        with pytest.raises(ProviderError) as info:
            p.complete(REQ)
        p2, _ = provider_with(message('{"title": "x", "score": 0.1}'))
        p2.complete(REQ)
    finally:
        root.removeHandler(handler)
        root.setLevel(old)
    logs = stream.getvalue()
    assert "llm_call" in logs and "llm_call_failed" in logs
    assert FAKE_KEY not in logs
    assert FAKE_KEY not in str(info.value)
    assert FAKE_KEY not in repr(p)


def test_log_redaction_of_secret_values() -> None:
    record = logging.LogRecord("t", logging.INFO, "", 0, f"key={FAKE_KEY}", None, None)
    record.fields = {"api_key": FAKE_KEY, "note": FAKE_KEY}
    out = json.loads(JsonFormatter().format(record))
    assert FAKE_KEY not in json.dumps(out)


def test_invalid_retry_config_rejected() -> None:
    with pytest.raises(ValueError):
        AnthropicProvider(model_id="m", api_key=FAKE_KEY, max_retries=50)
    with pytest.raises(ProviderNotConfiguredError):
        AnthropicProvider(model_id="m", api_key="")


def test_fake_provider_scripted_and_exhaustion() -> None:
    fake = FakeProvider([{"a": 1}, "garbage"])
    assert fake.complete(REQ).output == {"a": 1}
    assert fake.complete(replace(REQ, user="2")).output is None
    with pytest.raises(ProviderError):
        fake.complete(REQ)
    assert len(fake.requests) == 3


def test_api_schema_strips_nested_constraints() -> None:
    schema = {
        "type": "object",
        "properties": {"items": {"type": "array", "minItems": 1, "items": {"pattern": "x"}}},
    }
    out = api_schema(schema)
    assert out == {"type": "object", "properties": {"items": {"type": "array", "items": {}}}}

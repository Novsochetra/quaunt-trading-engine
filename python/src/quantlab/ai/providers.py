"""LLM provider abstraction.

* :class:`LLMProvider` - protocol every provider implements (one structured completion per call).
* :class:`AnthropicProvider` - Claude via the official ``anthropic`` SDK. Structured output is
  requested with ``output_config.format`` (JSON Schema), so the response is machine-validated
  again by :mod:`quantlab.ai.guardrails`. The API key comes only from the environment
  (``Settings.secret("ANTHROPIC_API_KEY")``) and is never logged or stored.
* :class:`FakeProvider` - deterministic scripted responses for tests and dry runs. No network.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from quantlab.common.config import Settings, load_settings
from quantlab.common.log import get_logger, log_event

log = get_logger(__name__)

DEFAULT_TIMEOUT_S = 120.0
DEFAULT_MAX_RETRIES = 2
MAX_RETRIES_CAP = 5
# Models that accept the server-side refusal fallback ("default" routing).
_FALLBACK_MODELS = frozenset(
    {
        "claude-opus-5-5",
        "claude-opus-5",
        "claude-fable-5-1",
        "claude-fable-5-2",
        "claude-sonnet-5-5",
    }
)
_FALLBACK_BETA = "server-side-fallback-2026-07-01"

# JSON-Schema keywords the structured-output API does not enforce; they are stripped from the
# schema sent to the API and enforced client-side by guardrails (full schema validation).
_API_UNSUPPORTED_KEYWORDS = frozenset(
    {
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minLength",
        "maxLength",
        "pattern",
        "minItems",
        "maxItems",
        "uniqueItems",
        "default",
        "examples",
        "$schema",
        "$id",
        "title",
    }
)


class ProviderError(RuntimeError):
    """The provider could not produce a usable response."""


class ProviderNotConfiguredError(ProviderError):
    """The provider is missing configuration (e.g. no API key in the environment)."""


class ProviderRefusalError(ProviderError):
    """The model declined the request (``stop_reason == 'refusal'``)."""


@dataclass(frozen=True)
class LLMRequest:
    system: str
    user: str
    output_schema: dict[str, Any]
    max_tokens: int = 16000
    effort: str | None = "high"
    task: str = "other"


@dataclass(frozen=True)
class LLMResponse:
    provider: str
    model: str
    output: dict[str, Any] | None
    raw_text: str
    stop_reason: str | None
    input_tokens: int
    output_tokens: int
    request_id: str | None = None


class LLMProvider(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def model(self) -> str: ...

    def complete(self, request: LLMRequest) -> LLMResponse: ...


def api_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Copy of ``schema`` without keywords the structured-output API does not support."""

    def strip(node: Any) -> Any:
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            for k, v in node.items():
                if k in {"properties", "$defs"} and isinstance(v, dict):
                    # keys here are property/definition names, not keywords
                    out[k] = {name: strip(sub) for name, sub in v.items()}
                elif k not in _API_UNSUPPORTED_KEYWORDS:
                    out[k] = strip(v)
            return out
        if isinstance(node, list):
            return [strip(v) for v in node]
        return node

    out: dict[str, Any] = strip(schema)
    return out


def parse_json_object(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


@dataclass
class AnthropicProvider:
    """Claude through the official SDK. Construct with :meth:`from_settings`."""

    model_id: str
    api_key: str = field(repr=False)
    timeout_s: float = DEFAULT_TIMEOUT_S
    max_retries: int = DEFAULT_MAX_RETRIES
    use_refusal_fallback: bool = True
    client_factory: Callable[..., Any] | None = field(default=None, repr=False)
    _client: Any = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.api_key:
            raise ProviderNotConfiguredError(
                "ANTHROPIC_API_KEY is not set; real Claude calls are unavailable "
                "(use --provider fake for dry runs)"
            )
        if not 0 <= self.max_retries <= MAX_RETRIES_CAP:
            raise ValueError(f"max_retries must be within [0, {MAX_RETRIES_CAP}]")
        if self.timeout_s <= 0:
            raise ValueError("timeout_s must be positive")

    @classmethod
    def from_settings(cls, settings: Settings | None = None, **kwargs: Any) -> AnthropicProvider:
        settings = settings or load_settings()
        key = settings.secret("ANTHROPIC_API_KEY")
        if not key:
            raise ProviderNotConfiguredError(
                "ANTHROPIC_API_KEY is not set; real Claude calls are unavailable "
                "(use --provider fake for dry runs)"
            )
        return cls(model_id=settings.anthropic_model, api_key=key, **kwargs)

    @property
    def name(self) -> str:
        return "anthropic"

    @property
    def model(self) -> str:
        return self.model_id

    def _get_client(self) -> Any:
        if self._client is None:
            if self.client_factory is not None:
                factory = self.client_factory
            else:
                import anthropic  # noqa: PLC0415 - optional dependency (extra "ai")

                factory = anthropic.Anthropic
            self._client = factory(
                api_key=self.api_key, timeout=self.timeout_s, max_retries=self.max_retries
            )
        return self._client

    def complete(self, request: LLMRequest) -> LLMResponse:
        client = self._get_client()
        output_config: dict[str, Any] = {
            "format": {"type": "json_schema", "schema": api_schema(request.output_schema)}
        }
        if request.effort:
            output_config["effort"] = request.effort
        params: dict[str, Any] = {
            "model": self.model_id,
            "max_tokens": request.max_tokens,
            "system": request.system,
            "messages": [{"role": "user", "content": request.user}],
            "output_config": output_config,
        }
        try:
            if self.use_refusal_fallback and self.model_id in _FALLBACK_MODELS:
                message = client.beta.messages.create(
                    **params, betas=[_FALLBACK_BETA], fallbacks="default"
                )
            else:
                message = client.messages.create(**params)
        except Exception as exc:  # SDK errors (timeouts, 4xx/5xx after bounded retries)
            log_event(
                log,
                "llm_call_failed",
                logging.WARNING,
                provider=self.name,
                model=self.model_id,
                task=request.task,
                error_type=type(exc).__name__,
            )
            raise ProviderError(f"Anthropic request failed: {type(exc).__name__}") from exc

        stop_reason = getattr(message, "stop_reason", None)
        usage = getattr(message, "usage", None)
        input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
        output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
        served_model = str(getattr(message, "model", None) or self.model_id)
        request_id = getattr(message, "_request_id", None)
        log_event(
            log,
            "llm_call",
            provider=self.name,
            model=served_model,
            task=request.task,
            stop_reason=stop_reason,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            request_id=request_id,
        )
        if stop_reason == "refusal":
            raise ProviderRefusalError("model declined the request (stop_reason=refusal)")
        if stop_reason == "max_tokens":
            raise ProviderError("response truncated at max_tokens; output not usable")
        text = "".join(
            str(getattr(b, "text", "")) for b in message.content if getattr(b, "type", "") == "text"
        )
        return LLMResponse(
            provider=self.name,
            model=served_model,
            output=parse_json_object(text),
            raw_text=text,
            stop_reason=stop_reason,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            request_id=request_id if isinstance(request_id, str) else None,
        )


Responder = Callable[[LLMRequest], dict[str, Any] | str]


class FakeProvider:
    """Deterministic provider: returns scripted responses in order, or calls a responder.

    A scripted response may be a dict (structured output) or a raw string (to exercise
    malformed-output handling). All requests are recorded in :attr:`requests`.
    """

    def __init__(
        self,
        responses: Sequence[dict[str, Any] | str] | None = None,
        *,
        responder: Responder | None = None,
        model: str = "fake-model-1",
    ) -> None:
        if (responses is None) == (responder is None):
            raise ValueError("provide exactly one of responses or responder")
        self._responses = list(responses or [])
        self._responder = responder
        self._model = model
        self.requests: list[LLMRequest] = []

    @property
    def name(self) -> str:
        return "fake"

    @property
    def model(self) -> str:
        return self._model

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if self._responder is not None:
            scripted = self._responder(request)
        elif self._responses:
            scripted = self._responses.pop(0)
        else:
            raise ProviderError("FakeProvider has no scripted responses left")
        text = scripted if isinstance(scripted, str) else json.dumps(scripted, sort_keys=True)
        return LLMResponse(
            provider=self.name,
            model=self._model,
            output=parse_json_object(text),
            raw_text=text,
            stop_reason="end_turn",
            input_tokens=len(request.system.split()) + len(request.user.split()),
            output_tokens=len(text.split()),
        )

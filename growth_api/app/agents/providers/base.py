"""The provider-neutral request, response and error.

Messages are plain JSON so a run can be checkpointed and resumed:

    {"role": "user", "text": "..."}
    {"role": "assistant", "text": "...", "tool_calls": [{"id", "name", "args"}],
     "raw": {"provider": "...", "model": "...", "content": [...]}}
    {"role": "tool", "results": [{"id", "name", "content", "is_error"}]}

`raw` holds the vendor's own content blocks. They go back unchanged to the same model, which
reasoning models require, and are dropped when a different model continues the conversation.
History is append-only: nothing already sent is ever edited.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    args: dict[str, Any] | None      # None: the arguments were not a JSON object


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int = 0            # every input token, cached ones included
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    provider_cost_usd: float | None = None


@dataclass(frozen=True, slots=True)
class ProviderRequest:
    model: str
    tier: str
    system: str
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]] = field(default_factory=list)   # {"name", "description", "schema"}
    max_output_tokens: int = 8000
    timeout_seconds: float = 300.0


@dataclass(frozen=True, slots=True)
class ProviderResponse:
    text: str
    tool_calls: tuple[ToolCall, ...]
    stop: str                         # end | tool_use | max_tokens | paused
    usage: Usage
    model: str
    request_id: str
    raw: list[dict[str, Any]]


class ProviderError(RuntimeError):
    """A failed call, classified. `code` is from a closed list and `str()` is safe to show."""

    #: Worth trying another provider: this one is unwell, or cannot take this request.
    FALLBACK = frozenset({"rate_limited", "overloaded", "timeout", "unreachable", "server_error",
                          "not_configured", "circuit_open", "auth_rejected", "model_not_found",
                          "refused", "schema_failed", "data_class_refused"})
    #: Says something about the provider's health, so it counts towards the circuit breaker.
    UNHEALTHY = frozenset({"rate_limited", "overloaded", "timeout", "unreachable", "server_error",
                           "auth_rejected"})

    def __init__(self, code: str, message: str, *, request_id: str = "",
                 usage: Usage | None = None):
        super().__init__(message)
        self.code = code
        self.request_id = request_id
        self.usage = usage


class Provider(ABC):
    name: str = ""

    @abstractmethod
    def configured(self) -> bool: ...

    @abstractmethod
    def complete(self, request: ProviderRequest) -> ProviderResponse: ...


#: Schema keywords sent to a provider. The rest are written into the description and enforced by
#: tool_executor, because strict tool modes reject length and range keywords.
_WIRE = {"type", "properties", "required", "additionalProperties", "items", "enum", "description"}


def wire_schema(schema: dict) -> dict:
    notes = [f"{label} {schema[key]}" for key, label in
             (("minLength", "min length"), ("maxLength", "max length"), ("minimum", "min"),
              ("maximum", "max"), ("minItems", "min items"), ("maxItems", "max items"),
              ("pattern", "format"))
             if key in schema and not (key == "minLength" and not schema[key])]
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key not in _WIRE:
            continue
        if key == "properties":
            value = {k: wire_schema(v) for k, v in value.items()}
        elif key == "items":
            value = wire_schema(value)
        out[key] = value
    if notes:
        out["description"] = f"{out.get('description', '')} ({', '.join(notes)})".strip()
    return out

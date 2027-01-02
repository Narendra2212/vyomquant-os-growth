"""Claude through the official SDK's Messages API.

Only ANTHROPIC_API_KEY is used: the SDK would otherwise fall back to other credentials it finds on
the host. Effort is set per tier because the models default to different levels. Requests opt in to
Anthropic's server-side refusal fallback where the model supports it, so a classifier false
positive is answered by another Claude model in the same call.
"""
from __future__ import annotations

import os
from typing import Any

from .base import (Provider, ProviderError, ProviderRequest, ProviderResponse, ToolCall, Usage,
                   wire_schema)

EFFORT = {"fast": "low", "balanced": "medium", "reasoning": "high", "independent_review": "high"}
FALLBACK_BETA = "server-side-fallback-2026-07-01"
#: Models that accept `fallbacks: "default"`. Haiku has no server-side fallback.
_FALLBACK_MODELS = ("claude-opus-5", "claude-sonnet-5-5", "claude-sonnet-5-6", "claude-fable-5-1",
                    "claude-fable-5-2")
#: The API's documented ceiling on non-streaming output that stays inside SDK timeouts.
MAX_OUTPUT = 16_000


class AnthropicProvider(Provider):
    name = "anthropic"

    def configured(self) -> bool:
        return bool(os.getenv("ANTHROPIC_API_KEY", "").strip())

    def _client(self, timeout: float):
        import anthropic

        key = os.getenv("ANTHROPIC_API_KEY", "").strip()
        if not key:
            raise ProviderError("not_configured", "ANTHROPIC_API_KEY is not set.")
        return anthropic.Anthropic(api_key=key, timeout=timeout, max_retries=2)

    @staticmethod
    def build(request: ProviderRequest) -> dict[str, Any]:
        """The exact keyword arguments of the call. Separate so tests can read them."""
        kwargs: dict[str, Any] = {
            "model": request.model,
            "max_tokens": min(request.max_output_tokens, MAX_OUTPUT),
            "system": [{"type": "text", "text": request.system,
                        "cache_control": {"type": "ephemeral"}}],
            "cache_control": {"type": "ephemeral"},
            "messages": [_message(m, request.model) for m in request.messages],
            "output_config": {"effort": EFFORT[request.tier]},
        }
        if request.tools:
            kwargs["tools"] = [{"name": t["name"], "description": t["description"],
                                "input_schema": wire_schema(t["schema"]), "strict": True}
                               for t in request.tools]
        if request.model.startswith(_FALLBACK_MODELS):
            kwargs["betas"] = [FALLBACK_BETA]
            kwargs["fallbacks"] = "default"
        return kwargs

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        import anthropic

        client = self._client(request.timeout_seconds)
        kwargs = self.build(request)
        try:
            try:
                message = client.beta.messages.create(**kwargs)
            except anthropic.BadRequestError as exc:
                if "too complex" not in str(exc).lower() or not request.tools:
                    raise
                # The combined schemas passed the API's compile limit. Strict mode is a help to the
                # model, not our check: tool_executor validates every argument either way.
                kwargs["tools"] = [{k: v for k, v in t.items() if k != "strict"}
                                   for t in kwargs["tools"]]
                message = client.beta.messages.create(**kwargs)
        except anthropic.RateLimitError as exc:
            raise _error("rate_limited", "Claude rate-limited the request.", exc) from None
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
            raise _error("auth_rejected", "Claude rejected the API key.", exc) from None
        except anthropic.NotFoundError as exc:
            raise _error("model_not_found", "The configured Claude model was not found.",
                         exc) from None
        except anthropic.BadRequestError as exc:
            raise _error("bad_request", "Claude rejected the request as invalid.", exc) from None
        except anthropic.APITimeoutError as exc:
            raise _error("timeout", "Claude did not answer in time.", exc) from None
        except anthropic.APIStatusError as exc:
            code = "overloaded" if exc.status_code == 529 else (
                "server_error" if exc.status_code >= 500 else "bad_request")
            raise _error(code, f"Claude returned HTTP {exc.status_code}.", exc) from None
        except anthropic.APIConnectionError as exc:
            raise _error("unreachable", "Claude could not be reached.", exc) from None
        return parse(message)


def _error(code: str, text: str, exc: Exception) -> ProviderError:
    return ProviderError(code, text, request_id=str(getattr(exc, "request_id", "") or ""))


def _message(message: dict[str, Any], model: str) -> dict[str, Any]:
    if message["role"] == "user":
        return {"role": "user", "content": message["text"]}
    if message["role"] == "tool":
        # Every result of one turn in one user message, which is what keeps parallel calls working.
        return {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": r["id"], "content": r["content"],
             "is_error": bool(r.get("is_error"))} for r in message["results"]]}
    raw = message.get("raw") or {}
    if raw.get("provider") == "anthropic" and raw.get("model") == model:
        return {"role": "assistant", "content": raw["content"]}
    content: list[dict[str, Any]] = []
    if message.get("text"):
        content.append({"type": "text", "text": message["text"]})
    content += [{"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["args"] or {}}
                for c in message.get("tool_calls", ())]
    return {"role": "assistant", "content": content or [{"type": "text", "text": "(no text)"}]}


def parse(message: Any) -> ProviderResponse:
    u = message.usage
    cached = getattr(u, "cache_read_input_tokens", 0) or 0
    written = getattr(u, "cache_creation_input_tokens", 0) or 0
    usage = Usage(input_tokens=(u.input_tokens or 0) + cached + written, cached_tokens=cached,
                  cache_write_tokens=written, output_tokens=u.output_tokens or 0)
    request_id = str(getattr(message, "_request_id", "") or "")
    # Discard the content of these two: a tool call inside it may be cut off and must not run.
    if message.stop_reason == "refusal":
        raise ProviderError("refused", "Claude declined this request.", request_id=request_id,
                            usage=usage)
    if message.stop_reason == "schema_enforcement_failed":
        raise ProviderError("schema_failed", "Claude could not match the tool schema.",
                            request_id=request_id, usage=usage)
    calls, text = [], []
    for block in message.content:
        if block.type == "text":
            text.append(block.text)
        elif block.type == "tool_use":
            args = block.input
            calls.append(ToolCall(block.id, block.name, args if isinstance(args, dict) else None))
    stop = {"tool_use": "tool_use", "max_tokens": "max_tokens",
            "pause_turn": "paused"}.get(message.stop_reason, "end")
    if stop != "tool_use":
        calls = []
    return ProviderResponse("\n".join(text).strip(), tuple(calls), stop, usage, message.model,
                            request_id, message.to_dict(mode="json")["content"])

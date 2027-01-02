"""Grok through xAI's Responses API, with the same SDK and base URL as `llm.py`.

`llm.py` keeps serving content generation unchanged; this adapter is the agent runtime's path. Every
request sets `store=False`. Live search is not enabled: agents get outside facts from tools that
record a source and a time. Function schemas are checked by our own executor, so `strict` is sent
false rather than relying on a mode xAI's documentation could not be read to confirm here.
"""
from __future__ import annotations

import json
import os
from typing import Any

from .base import (Provider, ProviderError, ProviderRequest, ProviderResponse, ToolCall, Usage,
                   wire_schema)

EFFORT = {"fast": None, "balanced": "low", "reasoning": "medium", "independent_review": "medium"}


class XAIProvider(Provider):
    name = "xai"

    def configured(self) -> bool:
        return bool(os.getenv("XAI_API_KEY", "").strip())

    def _client(self, timeout: float):
        from openai import OpenAI

        from ...llm import XAI_BASE_URL

        key = os.getenv("XAI_API_KEY", "").strip()
        if not key:
            raise ProviderError("not_configured", "XAI_API_KEY is not set.")
        return OpenAI(api_key=key, base_url=XAI_BASE_URL, timeout=timeout, max_retries=2)

    @staticmethod
    def build(request: ProviderRequest) -> dict[str, Any]:
        items: list[dict[str, Any]] = [{"role": "system", "content": request.system}]
        for message in request.messages:
            items += _items(message, request.model)
        reasons = "non-reasoning" not in request.model
        kwargs: dict[str, Any] = {"model": request.model, "input": items, "store": False,
                                  "max_output_tokens": request.max_output_tokens}
        if request.tools:
            kwargs["tools"] = [{"type": "function", "name": t["name"],
                                "description": t["description"],
                                "parameters": wire_schema(t["schema"]), "strict": False}
                               for t in request.tools]
        if reasons:
            # With nothing stored on xAI's side, the encrypted reasoning has to travel with us.
            kwargs["include"] = ["reasoning.encrypted_content"]
            if EFFORT[request.tier]:
                kwargs["reasoning"] = {"effort": EFFORT[request.tier]}
        return kwargs

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        import openai

        client = self._client(request.timeout_seconds)
        try:
            response = client.responses.create(**self.build(request))
        except openai.RateLimitError as exc:
            raise _error("rate_limited", "Grok rate-limited the request.", exc) from None
        except (openai.AuthenticationError, openai.PermissionDeniedError) as exc:
            raise _error("auth_rejected", "xAI rejected the API key.", exc) from None
        except openai.NotFoundError as exc:
            raise _error("model_not_found", "The configured Grok model was not found.",
                         exc) from None
        except openai.APITimeoutError as exc:
            raise _error("timeout", "Grok did not answer in time.", exc) from None
        except openai.APIStatusError as exc:
            code = "server_error" if exc.status_code >= 500 else "bad_request"
            raise _error(code, f"xAI returned HTTP {exc.status_code}.", exc) from None
        except openai.APIConnectionError as exc:
            raise _error("unreachable", "xAI could not be reached.", exc) from None
        return parse(response)


def _error(code: str, text: str, exc: Exception) -> ProviderError:
    return ProviderError(code, text, request_id=str(getattr(exc, "request_id", "") or ""))


def _items(message: dict[str, Any], model: str) -> list[dict[str, Any]]:
    if message["role"] == "user":
        return [{"role": "user", "content": message["text"]}]
    if message["role"] == "tool":
        return [{"type": "function_call_output", "call_id": r["id"],
                 "output": ("ERROR: " if r.get("is_error") else "") + r["content"]}
                for r in message["results"]]
    raw = message.get("raw") or {}
    if raw.get("provider") == "xai" and raw.get("model") == model:
        return list(raw["content"])
    out: list[dict[str, Any]] = []
    if message.get("text"):
        out.append({"role": "assistant", "content": message["text"]})
    out += [{"type": "function_call", "call_id": c["id"], "name": c["name"],
             "arguments": json.dumps(c["args"] or {})} for c in message.get("tool_calls", ())]
    return out or [{"role": "assistant", "content": "(no text)"}]


def parse(response: Any) -> ProviderResponse:
    u = getattr(response, "usage", None)
    details = getattr(u, "input_tokens_details", None)
    usage = Usage(input_tokens=getattr(u, "input_tokens", 0) or 0,
                  cached_tokens=getattr(details, "cached_tokens", 0) or 0,
                  output_tokens=getattr(u, "output_tokens", 0) or 0)
    request_id = str(getattr(response, "_request_id", "") or getattr(response, "id", "") or "")
    if response.status == "failed":
        raise ProviderError("server_error", "Grok failed to produce a response.",
                            request_id=request_id, usage=usage)
    calls, text = [], []
    for item in response.output:
        if item.type == "function_call":
            try:
                args = json.loads(item.arguments or "{}")
            except ValueError:
                args = None
            calls.append(ToolCall(item.call_id, item.name, args if isinstance(args, dict) else None))
        elif item.type == "message":
            for part in item.content:
                if part.type == "output_text":
                    text.append(part.text)
                elif part.type == "refusal":
                    raise ProviderError("refused", "Grok declined this request.",
                                        request_id=request_id, usage=usage)
    if response.status == "incomplete":       # a cut-off call must not run
        stop, calls = "max_tokens", []
    else:
        stop = "tool_use" if calls else "end"
    return ProviderResponse("\n".join(text).strip(), tuple(calls), stop, usage, response.model,
                            request_id, [i.to_dict(mode="json") for i in response.output])

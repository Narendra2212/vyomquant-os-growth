"""A scripted provider for tests and local development. Never selected in production: the router uses
it only when AGENT_MOCK_PROVIDER is true, and every usage row it writes is marked `mock`.

Tests push turns with `script(...)`. With nothing scripted it reports that it is a mock and hands the
task to a person, so a local run ends honestly instead of inventing a result.
"""
from __future__ import annotations

import itertools
from collections import deque
from collections.abc import Callable
from dataclasses import replace

from .base import Provider, ProviderError, ProviderRequest, ProviderResponse, ToolCall, Usage

Turn = ProviderError | tuple[str, dict] | list[tuple[str, dict]] | str | Callable

_turns: deque[Turn] = deque()
_ids = itertools.count(1)
requests: list[ProviderRequest] = []


def script(*turns: Turn) -> None:
    _turns.extend(turns)


def reset() -> None:
    _turns.clear()
    requests.clear()


class MockProvider(Provider):
    name = "mock"

    def configured(self) -> bool:
        return True

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        requests.append(replace(request, messages=list(request.messages)))
        turn: Turn = _turns.popleft() if _turns else ("company__request_human", {
            "question": "The mock model provider is active, so no work was done.",
            "why": "AGENT_MOCK_PROVIDER is true."})
        if callable(turn) and not isinstance(turn, ProviderError):
            turn = turn(request)
        if isinstance(turn, ProviderError):
            raise turn
        calls = [] if isinstance(turn, str) else turn if isinstance(turn, list) else [turn]
        out = tuple(ToolCall(f"mock-{next(_ids)}", name, args) for name, args in calls)
        text = turn if isinstance(turn, str) else ""
        return ProviderResponse(text, out, "tool_use" if out else "end", Usage(1000, 0, 0, 100),
                                request.model, f"mock-{next(_ids)}", [])

"""Model providers behind one interface. Nothing outside this package imports a vendor SDK."""
from __future__ import annotations

from .base import Provider, ProviderError, ProviderRequest, ProviderResponse, ToolCall, Usage

NAMES = ("anthropic", "xai")


def get(name: str) -> Provider:
    if name == "anthropic":
        from .anthropic import AnthropicProvider
        return AnthropicProvider()
    if name == "xai":
        from .xai import XAIProvider
        return XAIProvider()
    if name == "mock":
        from .mock import MockProvider
        return MockProvider()
    raise ProviderError("unknown_provider", "No such model provider.")


__all__ = ["NAMES", "Provider", "ProviderError", "ProviderRequest", "ProviderResponse", "ToolCall",
           "Usage", "get"]

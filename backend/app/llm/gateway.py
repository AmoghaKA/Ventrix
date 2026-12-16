"""Compatibility wrapper.

The canonical LLM gateway implementation lives in app.core.llm_gateway.
This module re-exports it so existing imports continue to work.
"""

from app.core.llm_gateway import (  # noqa: F401
    LLMGateway,
    LLMGatewayError,
    LLMResponse,
    llm_gateway,
)

# Backward-compatible aliases
LLMProviderError = LLMGatewayError
LLMProvider = LLMGateway  # legacy name; kept for import compatibility

__all__ = [
    "LLMGateway",
    "LLMProvider",
    "LLMGatewayError",
    "LLMProviderError",
    "LLMResponse",
    "llm_gateway",
]

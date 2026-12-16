"""Process-local guard that keeps app-level test calls off live providers."""

from unittest.mock import patch

from app.core.provider_registry import (
    GeminiProvider,
    GroqProvider,
    MistralProvider,
    NvidiaProvider,
)

_PROVIDER_TYPES = (GeminiProvider, NvidiaProvider, MistralProvider, GroqProvider)
_provider_attempts = []
_guard_installed = False


class RealProviderGenerationBlocked(BaseException):
    """Raised outside normal gateway error handling if a live provider is called."""


async def _block_provider_generation(self, *args, **kwargs):
    _provider_attempts.append(self.name)
    raise RealProviderGenerationBlocked(
        f"Live provider generation is prohibited in tests: {self.name}"
    )


def provider_generation_attempts():
    """Return names of concrete live providers whose generation was attempted."""
    return list(_provider_attempts)


def clear_provider_generation_attempts():
    """Clear probe attempts after the guard's regression test exercises it."""
    _provider_attempts.clear()


def disable_external_llm():
    """Block concrete live providers and route singleton calls to the mock."""
    global _guard_installed

    from app.llm.gateway import llm_gateway

    llm_gateway.mock_mode = True
    llm_gateway.max_retries = 0
    # Keep provider status intact, but give the singleton no live providers to
    # order. Concrete provider methods are also blocked for any other gateway.
    llm_gateway.registry.ordered = lambda preferred_provider=None: []
    if not _guard_installed:
        for provider_type in _PROVIDER_TYPES:
            patcher = patch.object(provider_type, "generate", _block_provider_generation)
            patcher.start()
        _guard_installed = True

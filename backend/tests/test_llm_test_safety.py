"""Tests for the application gateway's no-live-provider test guard."""

import unittest

from app.llm.gateway import llm_gateway
from app.core.provider_registry import (
    GeminiProvider,
    GroqProvider,
    MistralProvider,
    NvidiaProvider,
)
from tests.llm_test_safety import (
    RealProviderGenerationBlocked,
    clear_provider_generation_attempts,
    disable_external_llm,
    provider_generation_attempts,
)


class LLMTestSafetyTests(unittest.IsolatedAsyncioTestCase):
    def test_guard_uses_mock_without_removing_provider_status(self):
        providers_before = llm_gateway.registry.providers

        disable_external_llm()

        self.assertTrue(llm_gateway.mock_mode)
        self.assertEqual(llm_gateway.max_retries, 0)
        self.assertEqual(llm_gateway.registry.ordered(), [])
        self.assertEqual(llm_gateway.registry.providers, providers_before)

    async def test_mocked_gateway_executes_without_touching_real_providers(self):
        disable_external_llm()

        response = await llm_gateway.generate(
            prompt="Safety test: this request must remain local.",
            agent_name="LLM safety test",
        )

        self.assertEqual(response.provider, "Mock LLM")
        self.assertEqual(provider_generation_attempts(), [])

    async def test_each_real_provider_generation_method_is_blocked(self):
        disable_external_llm()
        provider_types = (GeminiProvider, NvidiaProvider, MistralProvider, GroqProvider)
        expected_names = {provider_type.name for provider_type in provider_types}

        try:
            for provider_type in provider_types:
                provider = object.__new__(provider_type)
                with self.assertRaises(RealProviderGenerationBlocked):
                    await provider.generate(prompt="This call must be blocked before networking.")
            self.assertEqual(set(provider_generation_attempts()), expected_names)
        finally:
            clear_provider_generation_attempts()


if __name__ == "__main__":
    unittest.main()

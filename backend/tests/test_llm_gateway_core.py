"""Comprehensive tests for the Ventrix core LLM gateway (mocked providers)."""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from pydantic import BaseModel

from app.core.config import Settings
from app.core.llm_gateway import LLMGateway, LLMGatewayError
from app.core.provider_registry import (
    BaseProvider,
    GeminiProvider,
    MistralProvider,
    NvidiaProvider,
    ProviderAuthenticationError,
    ProviderConfigurationError,
    ProviderInvalidResponseError,
    ProviderRateLimitError,
    ProviderResult,
    ProviderServiceError,
    ProviderTimeoutError,
)
from app.core.usage_manager import LLMUsageManager


class SampleOutput(BaseModel):
    message: str


class FakeProvider(BaseProvider):
    def __init__(self, name, key, configured=True, text='{"message":"ok"}', error=None, priority=1, model="test-model"):
        super().__init__(timeout_seconds=1.0)
        self.name = name
        self.key = key
        self.model = model
        self.api_key = "key" if configured else ""
        self.priority = priority
        self._text = text
        self._error = error
        self.calls = 0
        self.last_prompt = ""

    async def generate(self, prompt, *, system_prompt=None, temperature=0.7, max_tokens=2048, response_schema=None):
        self.calls += 1
        self.last_prompt = prompt
        if self._error:
            raise self._error
        return ProviderResult(text=self._text, model=self.model, provider=self.name, usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})


class LLMGatewayCoreTests(unittest.IsolatedAsyncioTestCase):
    def make_gateway(self, providers, mock_mode=False, max_retries=0):
        gw = LLMGateway(providers=providers, mock_mode=mock_mode, max_retries=max_retries, retry_backoff_seconds=0)
        return gw

    async def test_gemini_success(self):
        gw = self.make_gateway([FakeProvider("Google Gemini", "gemini", priority=1)])
        res = await gw.generate("hello", response_schema=SampleOutput)
        self.assertTrue(res.success)
        self.assertEqual(res.provider, "Google Gemini")
        self.assertEqual(res.generated_text, '{"message":"ok"}')

    async def test_schema_prompt_includes_json_instruction_for_groq(self):
        provider = FakeProvider("Groq", "groq", priority=1)
        gw = self.make_gateway([provider])

        res = await gw.generate("Summarize the risks.", response_schema=SampleOutput)

        self.assertIn("json", provider.last_prompt.lower())
        self.assertEqual(res.parsed.message, "ok")
        self.assertEqual(res.parsed.message, "ok")
        self.assertFalse(res.fallback_used)
        self.assertIsNotNone(res.request_id)
        self.assertGreaterEqual(res.latency, 0)

    async def test_nvidia_success(self):
        gw = self.make_gateway([FakeProvider("NVIDIA Nemotron", "nvidia", priority=1)])
        res = await gw.generate("hello")
        self.assertEqual(res.provider, "NVIDIA Nemotron")
        self.assertTrue(res.success)

    async def test_mistral_success(self):
        gw = self.make_gateway([FakeProvider("Mistral", "mistral", priority=1)])
        res = await gw.generate("hello")
        self.assertEqual(res.provider, "Mistral")

    async def test_gemini_to_nvidia_fallback_on_rate_limit(self):
        gemini = FakeProvider("Google Gemini", "gemini", priority=1, error=ProviderRateLimitError("rate limited", status_code=429))
        nvidia = FakeProvider("NVIDIA Nemotron", "nvidia", priority=2)
        gw = self.make_gateway([gemini, nvidia])
        res = await gw.generate("hello")
        self.assertEqual(res.provider, "NVIDIA Nemotron")
        self.assertTrue(res.fallback_used)
        self.assertTrue(any(e["reason"] == "ProviderRateLimitError" for e in res.fallback_history))

    async def test_gemini_to_nvidia_to_mistral_fallback(self):
        gemini = FakeProvider("Google Gemini", "gemini", priority=1, error=ProviderServiceError("down", status_code=503, retryable=True))
        nvidia = FakeProvider("NVIDIA Nemotron", "nvidia", priority=2, error=ProviderTimeoutError("timeout"))
        mistral = FakeProvider("Mistral", "mistral", priority=3)
        gw = self.make_gateway([gemini, nvidia, mistral])
        res = await gw.generate("hello")
        self.assertEqual(res.provider, "Mistral")
        self.assertTrue(res.fallback_used)
        self.assertEqual(len(res.fallback_history), 2)

    async def test_all_providers_fail_returns_structured_error(self):
        providers = [
            FakeProvider("Google Gemini", "gemini", priority=1, error=ProviderServiceError("down", status_code=503, retryable=True)),
            FakeProvider("NVIDIA Nemotron", "nvidia", priority=2, error=ProviderServiceError("down", status_code=503, retryable=True)),
            FakeProvider("Mistral", "mistral", priority=3, error=ProviderServiceError("down", status_code=503, retryable=True)),
        ]
        gw = self.make_gateway(providers)
        with self.assertRaises(LLMGatewayError) as ctx:
            await gw.generate("hello")
        self.assertIn("All configured LLM providers failed", str(ctx.exception))

    async def test_missing_api_credentials_skips_provider(self):
        gemini = FakeProvider("Google Gemini", "gemini", configured=False, priority=1)
        nvidia = FakeProvider("NVIDIA Nemotron", "nvidia", priority=2)
        gw = self.make_gateway([gemini, nvidia])
        res = await gw.generate("hello")
        self.assertEqual(res.provider, "NVIDIA Nemotron")
        self.assertTrue(any(e["reason"] == "not_configured" and e["from_provider"] == "Google Gemini" for e in res.fallback_history))

    async def test_invalid_api_credentials_marks_unavailable_and_falls_back(self):
        gemini = FakeProvider("Google Gemini", "gemini", priority=1, error=ProviderAuthenticationError("bad key", status_code=401))
        nvidia = FakeProvider("NVIDIA Nemotron", "nvidia", priority=2)
        gw = self.make_gateway([gemini, nvidia])
        res = await gw.generate("hello")
        self.assertEqual(res.provider, "NVIDIA Nemotron")
        self.assertTrue(any(e["reason"] == "invalid_credentials" for e in res.fallback_history))
        # Gemini should be marked unavailable after auth error.
        gemini_status = next(p for p in gw.provider_status() if p["name"] == "Google Gemini")
        self.assertFalse(gemini_status["available"])

    async def test_gemini_http_400_invalid_key_is_authentication_error(self):
        provider = GeminiProvider.__new__(GeminiProvider)
        BaseProvider.__init__(provider, timeout_seconds=1.0)
        provider.name = "Google Gemini"
        response = SimpleNamespace(
            status_code=400,
            text=(
                '{"error":{"message":"API key not valid. Please pass a valid API key.",'
                '"status":"INVALID_ARGUMENT"}}'
            ),
            headers={},
        )
        exc = httpx.HTTPStatusError(
            "400 Bad Request",
            request=httpx.Request("POST", "https://example.invalid"),
            response=httpx.Response(400),
        )
        exc.response = response

        classified = provider._classify_http_error(exc)

        self.assertIsInstance(classified, ProviderAuthenticationError)
        self.assertFalse(provider.available)

    async def test_obviously_malformed_gemini_key_is_skipped_without_network_call(self):
        provider = GeminiProvider(
            Settings(GEMINI_API_KEY="not a valid api key with spaces")
        )

        self.assertTrue(provider.configured)
        self.assertFalse(provider.available)
        self.assertEqual(provider.status()["last_error"], "invalid_key_format")

        # Newer Google key formats may not start with AIza; let Google validate
        # authorization rather than rejecting them locally.
        for api_key in ("AIza" + "a" * 35, "AQ.A" + "b" * 49):
            candidate = GeminiProvider(Settings(GEMINI_API_KEY=api_key))
            self.assertTrue(candidate.available)

    async def test_rate_limit_handling_retries_then_fallback(self):
        gemini = FakeProvider("Google Gemini", "gemini", priority=1, error=ProviderRateLimitError("429", status_code=429))
        nvidia = FakeProvider("NVIDIA Nemotron", "nvidia", priority=2)
        gw = LLMGateway(providers=[gemini, nvidia], mock_mode=False, max_retries=2, retry_backoff_seconds=0)
        res = await gw.generate("hello")
        self.assertEqual(res.provider, "NVIDIA Nemotron")
        self.assertEqual(gemini.calls, 3)  # 1 initial + 2 retries

    async def test_timeout_handling_retries_then_fallback(self):
        gemini = FakeProvider("Google Gemini", "gemini", priority=1, error=ProviderTimeoutError("timeout"))
        nvidia = FakeProvider("NVIDIA Nemotron", "nvidia", priority=2)
        gw = LLMGateway(providers=[gemini, nvidia], mock_mode=False, max_retries=1, retry_backoff_seconds=0)
        res = await gw.generate("hello")
        self.assertEqual(res.provider, "NVIDIA Nemotron")
        self.assertEqual(gemini.calls, 2)

    async def test_retry_then_success_same_provider(self):
        gemini = FakeProvider("Google Gemini", "gemini", priority=1)
        # Fail first call, succeed second.
        calls = {"n": 0}
        async def flaky_generate(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ProviderTimeoutError("temporary")
            return ProviderResult(text='{"message":"ok"}', model="gemini-test", provider="Google Gemini", usage={"total_tokens": 3})
        gemini.generate = flaky_generate  # type: ignore[assignment]
        gw = LLMGateway(providers=[gemini], mock_mode=False, max_retries=1, retry_backoff_seconds=0)
        res = await gw.generate("hello")
        self.assertEqual(res.provider, "Google Gemini")
        self.assertEqual(calls["n"], 2)
        self.assertFalse(res.fallback_used)

    async def test_invalid_user_input_not_retried_across_providers_as_success(self):
        gw = self.make_gateway([FakeProvider("Google Gemini", "gemini", priority=1)])
        with self.assertRaises(ValueError):
            await gw.generate("")
        with self.assertRaises(ValueError):
            await gw.generate("   ")

    async def test_usage_tracking(self):
        gw = self.make_gateway([
            FakeProvider("Google Gemini", "gemini", priority=1, text='{"message":"ok"}'),
        ])
        await gw.generate("hello", response_schema=SampleOutput)
        usage = gw.usage()
        self.assertEqual(usage["total_requests"], 1)
        self.assertEqual(usage["successful_requests"], 1)
        self.assertEqual(usage["failed_requests"], 0)
        self.assertIn("Google Gemini", usage["providers"])

    async def test_provider_status_endpoint_data(self):
        gw = self.make_gateway([
            FakeProvider("Google Gemini", "gemini", configured=True, priority=1),
            FakeProvider("NVIDIA Nemotron", "nvidia", configured=False, priority=2),
        ])
        status = gw.provider_status()
        names = {p["name"] for p in status}
        self.assertIn("Google Gemini", names)
        self.assertIn("NVIDIA Nemotron", names)
        nvidia = next(p for p in status if p["name"] == "NVIDIA Nemotron")
        self.assertFalse(nvidia["configured"])
        self.assertFalse(nvidia["available"])

    async def test_response_normalization(self):
        gw = self.make_gateway([FakeProvider("Google Gemini", "gemini", priority=1, text='{"message":"ok"}')])
        res = await gw.generate("hello", response_schema=SampleOutput)
        d = res.to_dict()
        for key in ("success", "provider", "model", "generated_text", "request_id", "usage", "latency", "fallback_used"):
            self.assertIn(key, d)
        self.assertEqual(d["provider"], "Google Gemini")
        self.assertTrue(d["success"])

    async def test_preferred_provider(self):
        gemini = FakeProvider("Google Gemini", "gemini", priority=1)
        nvidia = FakeProvider("NVIDIA Nemotron", "nvidia", priority=2)
        gw = self.make_gateway([gemini, nvidia])
        res = await gw.generate("hello", preferred_provider="nvidia")
        self.assertEqual(res.provider, "NVIDIA Nemotron")
        self.assertEqual(gemini.calls, 0)


class LLMUsageManagerTests(unittest.TestCase):
    def test_record_and_summary(self):
        mgr = LLMUsageManager()
        mgr.record_llm_request(
            request_id="r1", provider="Google Gemini", model="gemini-1.5-flash",
            success=True, latency_seconds=0.2, usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            fallback_used=False,
        )
        mgr.record_llm_request(
            request_id="r2", provider="Mistral", model="mistral-large-latest",
            success=False, latency_seconds=1.0, usage={}, fallback_used=True,
        )
        summary = mgr.get_usage_summary.__wrapped__(mgr) if hasattr(mgr.get_usage_summary, "__wrapped__") else None
        # Call without DB (it will try to open one; but we can check in-memory totals directly)
        self.assertEqual(mgr._totals["total_requests"], 2)
        self.assertEqual(mgr._totals["successful_requests"], 1)
        self.assertEqual(mgr._totals["failed_requests"], 1)
        self.assertEqual(mgr._totals["fallback_count"], 1)
        self.assertEqual(mgr._totals["total_tokens"], 15)
        self.assertIn("Google Gemini", mgr._providers)
        self.assertIn("Mistral", mgr._providers)


if __name__ == "__main__":
    unittest.main()

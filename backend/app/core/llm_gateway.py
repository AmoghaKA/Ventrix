"""Central LLM Gateway for Ventrix.

All agent LLM calls go through this module. Providers are tried in configured
priority order (Gemini -> NVIDIA Nemotron -> Mistral) with controlled retries
and fallback for retryable/provider failures.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any, Dict, List, Optional

from pydantic import BaseModel

from app.core.config import settings
from app.core.provider_registry import (
    BaseProvider,
    ProviderAuthenticationError,
    ProviderConfigurationError,
    ProviderError,
    ProviderInvalidResponseError,
    ProviderRateLimitError,
    ProviderRegistry,
    ProviderServiceError,
    ProviderTimeoutError,
)

logger = logging.getLogger("ventrix.llm.gateway")


class LLMGatewayError(Exception):
    """Raised when the gateway cannot produce a valid response."""


class LLMResponse:
    """Normalized gateway response.

    Includes fields required by the task and backward-compatible attributes used
    by existing Ventrix agents (provider/model/text/parsed/latency_ms/metadata).
    """

    def __init__(
        self,
        success: bool = True,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        generated_text: str = "",
        request_id: str = "",
        usage: Optional[Dict[str, Any]] = None,
        latency: float = 0.0,
        fallback_used: bool = False,
        fallback_history: Optional[List[Dict[str, Any]]] = None,
        error: Optional[str] = None,
        parsed: Any = None,
        metadata: Optional[Dict[str, Any]] = None,
        *,
        text: Optional[str] = None,
        latency_ms: Optional[float] = None,
    ):
        # Backward compat: old signature (provider, model, text, parsed, latency_ms, metadata)
        # Detect if called as LLMResponse(provider="x", model="y", text="...", parsed=...)
        if text is not None and not generated_text:
            generated_text = text
        if latency_ms is not None and not latency:
            latency = float(latency_ms) / 1000.0
        self.success = bool(success) if not isinstance(success, str) else True
        # Handle old positional style: LLMResponse("provider-name", "model", "text", parsed)
        # which would map badly; but old code used keywords mostly. Guard a bit.
        if isinstance(success, str) and provider is None:
            # very old positional: success was actually provider
            self.provider = success
            self.success = True
        else:
            self.provider = provider
        self.model = model
        self.generated_text = generated_text
        self.request_id = request_id or str(uuid.uuid4())
        self.usage = usage or {}
        self.latency = float(latency or 0.0)
        self.fallback_used = bool(fallback_used)
        self.fallback_history = fallback_history or []
        self.error = error
        self.parsed = parsed
        self.metadata = metadata or {}

    # Backward-compatible aliases
    @property
    def text(self) -> str:
        return self.generated_text

    @property
    def latency_ms(self) -> float:
        return self.latency * 1000.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "success": self.success,
            "provider": self.provider,
            "model": self.model,
            "generated_text": self.generated_text,
            "request_id": self.request_id,
            "usage": self.usage,
            "latency": self.latency,
            "fallback_used": self.fallback_used,
            "fallback_history": self.fallback_history,
            "error": self.error,
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)


class LLMGateway:
    def __init__(
        self,
        registry: Optional[ProviderRegistry] = None,
        *,
        providers: Optional[List[Any]] = None,
        timeout_seconds: Optional[float] = None,
        max_retries: Optional[int] = None,
        retry_backoff_seconds: Optional[float] = None,
        mock_mode: Optional[bool] = None,
    ) -> None:
        # Backward compat: allow passing providers list directly (old tests/code).
        if providers is not None:
            self.registry = ProviderRegistry(providers=providers)  # type: ignore[arg-type]
        else:
            self.registry = registry or ProviderRegistry()
        self.timeout_seconds = timeout_seconds if timeout_seconds is not None else settings.LLM_TIMEOUT_SECONDS
        if max_retries is None:
            # Preserve old behavior for direct-provider injection (tests/legacy callers).
            self.max_retries = 0 if providers is not None else settings.LLM_MAX_RETRIES
        else:
            self.max_retries = max_retries
        self.retry_backoff_seconds = settings.LLM_RETRY_BACKOFF_SECONDS if retry_backoff_seconds is None else retry_backoff_seconds
        self.mock_mode = settings.LLM_MOCK_MODE if mock_mode is None else mock_mode
        self._fallback_history: List[Dict[str, Any]] = []
        self._usage: Dict[str, Any] = {
            "total_requests": 0,
            "successful_requests": 0,
            "failed_requests": 0,
            "fallback_count": 0,
            "total_latency_seconds": 0.0,
            "providers": {},
        }
        self._lock = asyncio.Lock()

    @property
    def providers(self) -> List[Any]:
        return self.registry.providers

    def provider_status(self) -> List[Dict[str, Any]]:
        statuses = self.registry.status()
        # Add runtime usage counts for compatibility with existing endpoints/UI.
        providers_usage = self._usage.get("providers", {})
        for item in statuses:
            name = item.get("name")
            usage = providers_usage.get(name, {})
            item["usage_count"] = usage.get("requests", 0)
            item["successful_requests"] = usage.get("successful", 0)
            item["failed_requests"] = usage.get("failed", 0)
        return statuses

    def usage(self) -> Dict[str, Any]:
        # Return a copy-like structure safe for JSON serialization.
        data = json.loads(json.dumps(self._usage))
        # Backward compat: expose per-provider successful request counts at top level.
        for name, p in (data.get("providers") or {}).items():
            data.setdefault(name, p.get("successful", 0))
        return data

    def fallback_history(self) -> List[Dict[str, Any]]:
        return list(self._fallback_history)

    async def generate(
        self,
        prompt: str = "",
        system_prompt: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: int = 2048,
        preferred_provider: Optional[str] = None,
        *,
        # Backward-compatible kwargs used by existing agents/code
        agent_name: Optional[str] = None,
        response_schema: Optional[type[BaseModel]] = None,
        **kwargs: Any,
    ) -> LLMResponse:
        if prompt is None or (isinstance(prompt, str) and not prompt.strip()):
            raise ValueError("prompt must be a non-empty string")
        if not isinstance(prompt, str):
            raise ValueError("prompt must be a string")
        if max_tokens <= 0:
            raise ValueError("max_tokens must be greater than 0")
        if not (0.0 <= float(temperature) <= 2.0):
            raise ValueError("temperature must be between 0.0 and 2.0")

        # Allow legacy call style where prompt was passed as only positional/keyword.
        if agent_name is None:
            agent_name = kwargs.pop("agent_name", None)
        if response_schema is None:
            response_schema = kwargs.pop("response_schema", None)

        request_id = str(uuid.uuid4())
        started = time.perf_counter()
        providers = self.registry.ordered(preferred_provider)

        if self.mock_mode:
            # Keep mock mode for local dev/tests that rely on it; it is explicit config.
            mock = _MockProvider()
            providers = providers + [mock]  # type: ignore[list-item]

        fallback_events: List[Dict[str, Any]] = []
        errors: List[str] = []
        last_error: Optional[Exception] = None

        async with self._lock:
            self._usage["total_requests"] += 1

        for index, provider in enumerate(providers):
            provider_name = getattr(provider, "name", str(provider))
            provider_model = getattr(provider, "model", "")
            configured = bool(getattr(provider, "configured", False))
            available = bool(getattr(provider, "available", configured))

            if not configured:
                event = self._record_fallback(
                    request_id=request_id,
                    from_provider=provider_name,
                    to_provider=self._next_provider_name(providers, index),
                    reason="not_configured",
                )
                fallback_events.append(event)
                continue
            if not available:
                event = self._record_fallback(
                    request_id=request_id,
                    from_provider=provider_name,
                    to_provider=self._next_provider_name(providers, index),
                    reason="provider_unavailable",
                )
                fallback_events.append(event)
                continue

            for attempt in range(self.max_retries + 1):
                attempt_started = time.perf_counter()
                try:
                    logger.info(
                        "LLM request start request_id=%s agent=%s provider=%s model=%s attempt=%s/%s",
                        request_id,
                        agent_name or "unknown",
                        provider_name,
                        provider_model,
                        attempt + 1,
                        self.max_retries + 1,
                    )
                    result = await self._call_provider(
                        provider,
                        prompt,
                        system_prompt=system_prompt,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        response_schema=response_schema,
                    )
                    latency = time.perf_counter() - started
                    parsed = None
                    if response_schema is not None:
                        parsed = self._validate_schema(result.text, response_schema)

                    response = LLMResponse(
                        success=True,
                        provider=result.provider,
                        model=result.model,
                        generated_text=result.text,
                        request_id=request_id,
                        usage=self._normalize_usage(result.usage),
                        latency=latency,
                        fallback_used=len(fallback_events) > 0,
                        fallback_history=fallback_events,
                        parsed=parsed,
                        metadata={
                            "agent_name": agent_name,
                            "attempts": attempt + 1,
                            "provider_latency_seconds": time.perf_counter() - attempt_started,
                        },
                    )
                    await self._record_success(provider_name, response)
                    logger.info(
                        "LLM request success request_id=%s provider=%s model=%s latency_ms=%.2f fallback_used=%s",
                        request_id,
                        result.provider,
                        result.model,
                        response.latency_ms,
                        response.fallback_used,
                    )
                    return response

                except ProviderAuthenticationError as exc:
                    # Invalid credentials: mark unavailable and try next provider (no blind retry loop).
                    last_error = exc
                    errors.append(f"{provider_name}: {exc}")
                    if hasattr(provider, "mark_unavailable"):
                        try:
                            provider.mark_unavailable("invalid_credentials")
                        except Exception:
                            pass
                    event = self._record_fallback(
                        request_id=request_id,
                        from_provider=provider_name,
                        to_provider=self._next_provider_name(providers, index),
                        reason="invalid_credentials",
                    )
                    fallback_events.append(event)
                    await self._record_provider_failure(provider_name)
                    break

                except ProviderConfigurationError as exc:
                    last_error = exc
                    errors.append(f"{provider_name}: {exc}")
                    event = self._record_fallback(
                        request_id=request_id,
                        from_provider=provider_name,
                        to_provider=self._next_provider_name(providers, index),
                        reason="not_configured",
                    )
                    fallback_events.append(event)
                    await self._record_provider_failure(provider_name)
                    break

                except (ProviderRateLimitError, ProviderTimeoutError, ProviderServiceError, ProviderInvalidResponseError) as exc:
                    last_error = exc
                    errors.append(f"{provider_name}: {exc}")
                    should_retry = attempt < self.max_retries
                    if should_retry:
                        backoff = self._backoff_seconds(attempt, exc)
                        logger.warning(
                            "LLM retry scheduled request_id=%s provider=%s attempt=%s backoff_s=%.2f reason=%s",
                            request_id,
                            provider_name,
                            attempt + 1,
                            backoff,
                            exc.__class__.__name__,
                        )
                        await asyncio.sleep(backoff)
                        continue
                    # Retries exhausted: fallback to next provider.
                    event = self._record_fallback(
                        request_id=request_id,
                        from_provider=provider_name,
                        to_provider=self._next_provider_name(providers, index),
                        reason=exc.__class__.__name__,
                    )
                    fallback_events.append(event)
                    await self._record_provider_failure(provider_name)
                    break

                except ProviderError as exc:
                    # Non-retryable provider error (e.g. bad request). Do not blindly hammer same provider.
                    # If it's clearly an input/schema issue from our side, surface it; otherwise allow fallback.
                    last_error = exc
                    errors.append(f"{provider_name}: {exc}")
                    status_code = getattr(exc, "status_code", None)
                    if status_code == 400:
                        # Could be bad input; surface as gateway error (no fabricated output).
                        await self._record_provider_failure(provider_name)
                        await self._record_failure()
                        raise LLMGatewayError(f"Provider rejected request: {exc}") from exc
                    event = self._record_fallback(
                        request_id=request_id,
                        from_provider=provider_name,
                        to_provider=self._next_provider_name(providers, index),
                        reason=exc.__class__.__name__,
                    )
                    fallback_events.append(event)
                    await self._record_provider_failure(provider_name)
                    break

                except Exception as exc:  # noqa: BLE001
                    last_error = exc
                    errors.append(f"{provider_name}: {exc}")
                    # Unknown error: do not silently continue infinite loops; try next provider once.
                    event = self._record_fallback(
                        request_id=request_id,
                        from_provider=provider_name,
                        to_provider=self._next_provider_name(providers, index),
                        reason="unexpected_error",
                    )
                    fallback_events.append(event)
                    await self._record_provider_failure(provider_name)
                    break

        await self._record_failure()
        latency = time.perf_counter() - started
        detail = "; ".join(errors) if errors else (str(last_error) if last_error else "no configured provider")
        logger.error("LLM request failed request_id=%s latency_ms=%.2f detail=%s", request_id, latency * 1000, detail)
        raise LLMGatewayError(
            "All configured LLM providers failed. "
            f"request_id={request_id}. details={detail}"
        )

    async def _call_provider(
        self,
        provider: Any,
        prompt: str,
        *,
        system_prompt: Optional[str],
        temperature: float,
        max_tokens: int,
        response_schema: Any,
    ):
        # Groq requires the word "json" in the prompt when response_format is
        # json_object. Give every provider the exact response schema so models
        # do not improvise field names on structured calls.
        if response_schema is not None:
            schema = response_schema.model_json_schema()
            schema_instruction = (
                "Return a single valid JSON object that exactly matches this JSON Schema: "
                + json.dumps(schema, separators=(",", ":"))
            )
            system_prompt = (
                f"{system_prompt}\n{schema_instruction}"
                if system_prompt
                else schema_instruction
            )
            if "json" not in prompt.lower():
                prompt = f"{prompt}\n\nReturn only a valid JSON object."
        # New interface
        if hasattr(provider, "generate") and callable(getattr(provider, "generate")):
            return await provider.generate(
                prompt,
                system_prompt=system_prompt,
                temperature=temperature,
                max_tokens=max_tokens,
                response_schema=response_schema,
            )
        # Backward compat: old providers expose generate_text(prompt, response_schema)
        if hasattr(provider, "generate_text") and callable(getattr(provider, "generate_text")):
            text = provider.generate_text(prompt, response_schema)
            if asyncio.iscoroutine(text):
                text = await text
            name = getattr(provider, "name", str(provider))
            model = getattr(provider, "model", "")
            return type("ProviderResult", (), {"text": str(text), "model": model, "provider": name, "usage": {}, "raw": None})()
        raise ProviderError(f"Provider {getattr(provider, 'name', provider)} has no supported generate method")

    def _backoff_seconds(self, attempt: int, exc: Exception) -> float:
        # Exponential backoff with small cap; respect Retry-After for rate limits.
        if isinstance(exc, ProviderRateLimitError) and exc.retry_after is not None:
            return min(max(exc.retry_after, 0.0), 10.0)
        return min(self.retry_backoff_seconds * (2 ** attempt), 8.0)

    def _next_provider_name(self, providers: List[BaseProvider], index: int) -> Optional[str]:
        for provider in providers[index + 1:]:
            name = getattr(provider, "name", None)
            if name:
                return name
        return None

    def _record_fallback(self, *, request_id: str, from_provider: str, to_provider: Optional[str], reason: str) -> Dict[str, Any]:
        event = {
            "request_id": request_id,
            "from_provider": from_provider,
            "to_provider": to_provider,
            "reason": reason,
            "timestamp": time.time(),
        }
        self._fallback_history.append(event)
        # Keep bounded history in memory.
        if len(self._fallback_history) > 200:
            self._fallback_history = self._fallback_history[-200:]
        return event

    async def _record_success(self, provider_name: str, response: LLMResponse) -> None:
        async with self._lock:
            self._usage["successful_requests"] += 1
            self._usage["total_latency_seconds"] += response.latency
            if response.fallback_used:
                self._usage["fallback_count"] += 1
            p = self._usage["providers"].setdefault(provider_name, self._empty_provider_usage())
            p["requests"] += 1
            p["successful"] += 1
            p["total_latency_seconds"] += response.latency
            self._apply_usage_tokens(p, response.usage)
        self._persist_usage(response=response, success=True)

    async def _record_provider_failure(self, provider_name: str) -> None:
        async with self._lock:
            p = self._usage["providers"].setdefault(provider_name, self._empty_provider_usage())
            p["requests"] += 1
            p["failed"] += 1

    async def _record_failure(self) -> None:
        async with self._lock:
            self._usage["failed_requests"] += 1

    @staticmethod
    def _empty_provider_usage() -> Dict[str, Any]:
        return {
            "requests": 0,
            "successful": 0,
            "failed": 0,
            "total_latency_seconds": 0.0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }

    @staticmethod
    def _apply_usage_tokens(provider_usage: Dict[str, Any], usage: Dict[str, Any]) -> None:
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = usage.get(key)
            if isinstance(value, (int, float)):
                provider_usage[key] += int(value)

    @staticmethod
    def _normalize_usage(usage: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not usage:
            return {}
        out: Dict[str, Any] = {}
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = usage.get(key)
            if isinstance(value, (int, float)):
                out[key] = int(value)
        # preserve provider-specific extras when safe/simple
        for key, value in usage.items():
            if key not in out and isinstance(value, (str, int, float, bool)) or value is None:
                out.setdefault(key, value)
        return out

    def _validate_schema(self, text: str, schema: type[BaseModel]) -> Any:
        cleaned = (text or "").strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`")
            if cleaned.lower().startswith("json"):
                cleaned = cleaned[4:].strip()
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise ProviderInvalidResponseError(f"invalid JSON from LLM: {exc}") from exc
        try:
            return schema.model_validate(data)
        except Exception as exc:  # noqa: BLE001
            raise ProviderInvalidResponseError(f"response did not match schema: {exc}") from exc

    def _persist_usage(self, *, response: LLMResponse, success: bool) -> None:
        # Best-effort persistence; never fail the main request because usage logging failed.
        try:
            from app.core.usage_manager import llm_usage_manager

            llm_usage_manager.record_llm_request(
                request_id=response.request_id,
                provider=response.provider or "unknown",
                model=response.model or "",
                success=success,
                latency_seconds=response.latency,
                usage=response.usage,
                fallback_used=response.fallback_used,
            )
        except Exception:
            logger.debug("LLM usage persistence skipped", exc_info=True)


class _MockProvider:
    """Internal mock provider used when LLM_MOCK_MODE is enabled."""

    name = "Mock LLM"
    key = "mock"
    model = "mock-model"
    priority = 999
    configured = True
    available = True
    api_key = "mock"

    async def generate(self, prompt: str, *, system_prompt=None, temperature=0.7, max_tokens=2048, response_schema=None):
        from app.llm.providers.mock import _mock_object

        if response_schema is None:
            text = json.dumps({"message": "mock response", "echo": prompt[:200]})
        else:
            text = json.dumps(_mock_object(response_schema))
        return type("R", (), {"text": text, "model": self.model, "provider": self.name, "usage": {"total_tokens": 0}})()


llm_gateway = LLMGateway()

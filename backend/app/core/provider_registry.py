"""Provider registry for Ventrix LLM gateway.

Manages Gemini (primary), NVIDIA Nemotron (secondary), and Mistral (fallback).
Providers share a consistent interface and never expose credentials.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

import httpx

from app.core.config import Settings, settings

logger = logging.getLogger("ventrix.llm.providers")
# Avoid leaking request URLs/headers in logs from HTTP clients.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


class ProviderError(Exception):
    """Base provider error."""

    def __init__(self, message: str, *, status_code: Optional[int] = None, retryable: bool = False):
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


class ProviderConfigurationError(ProviderError):
    """Missing or invalid provider configuration (not retryable on same provider)."""


class ProviderAuthenticationError(ProviderError):
    """Invalid credentials (mark unavailable / try next provider)."""


class ProviderRateLimitError(ProviderError):
    """Rate limit / quota exceeded (retryable, fallback-eligible)."""

    def __init__(self, message: str, *, status_code: Optional[int] = None, retry_after: Optional[float] = None):
        super().__init__(message, status_code=status_code, retryable=True)
        self.retry_after = retry_after


class ProviderTimeoutError(ProviderError):
    """Timeout / transient network issue (retryable, fallback-eligible)."""

    def __init__(self, message: str):
        super().__init__(message, retryable=True)


class ProviderServiceError(ProviderError):
    """Upstream service error (5xx / unavailable) (retryable, fallback-eligible)."""


class ProviderInvalidResponseError(ProviderError):
    """Provider returned an invalid/unexpected response."""


@dataclass
class ProviderResult:
    """Raw provider generation result."""

    text: str
    model: str
    provider: str
    usage: Dict[str, Any] = field(default_factory=dict)
    raw: Optional[Dict[str, Any]] = None


class BaseProvider:
    """Consistent provider interface."""

    name: str = ""
    key: str = ""
    model: str = ""
    api_key: str = ""
    timeout_seconds: float = 30.0
    priority: int = 100
    api_base: str = ""

    def __init__(self, timeout_seconds: Optional[float] = None):
        if timeout_seconds is not None:
            self.timeout_seconds = timeout_seconds
        self._available = True
        self._last_error: Optional[str] = None

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.api_key.strip())

    @property
    def available(self) -> bool:
        return self.configured and self._available

    def mark_unavailable(self, reason: str) -> None:
        self._available = False
        self._last_error = reason
        logger.warning("Provider marked unavailable provider=%s reason=%s", self.name, reason)

    def mark_available(self) -> None:
        if self.configured:
            self._available = True
            self._last_error = None

    def status(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "model": self.model,
            "configured": self.configured,
            "available": self.available,
            "priority": self.priority,
            "last_error": self._last_error,
        }

    async def generate(
        self,
        prompt: str,
        *,
        system_prompt: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: int = 2048,
        response_schema: Any = None,
    ) -> ProviderResult:
        raise NotImplementedError

    # Backward-compatible method used by existing code paths.
    async def generate_text(self, prompt: str, response_schema: Any = None) -> str:
        result = await self.generate(prompt, temperature=0.2, max_tokens=2048, response_schema=response_schema)
        return result.text

    def _classify_http_error(self, exc: httpx.HTTPStatusError) -> ProviderError:
        status = exc.response.status_code
        body = ""
        try:
            body = exc.response.text[:300]
        except Exception:
            body = ""
        msg = f"{self.name} HTTP {status}"
        if status in (401, 403):
            err = ProviderAuthenticationError(f"{msg}: authentication/permission error", status_code=status)
            self.mark_unavailable("invalid_credentials")
            return err
        if status == 429:
            retry_after = None
            ra = exc.response.headers.get("retry-after")
            if ra:
                try:
                    retry_after = float(ra)
                except ValueError:
                    retry_after = None
            return ProviderRateLimitError(f"{msg}: rate limited", status_code=status, retry_after=retry_after)
        if status == 408:
            return ProviderTimeoutError(f"{msg}: request timeout")
        if status >= 500:
            return ProviderServiceError(f"{msg}: service unavailable", status_code=status, retryable=True)
        if status == 400:
            # Some providers (notably Google Gemini) report invalid API keys as
            # 400 INVALID_ARGUMENT. Treat credential/key failures as auth errors
            # so the gateway can fall back to another configured provider.
            lowered = body.lower()
            auth_markers = (
                "api key not valid",
                "api_key_invalid",
                "invalid api key",
                "invalid_api_key",
                "unauthenticated",
                "authentication",
                "permission denied",
                "invalid credentials",
            )
            if any(marker in lowered for marker in auth_markers):
                err = ProviderAuthenticationError(
                    f"{msg}: authentication/permission error {body}".strip(),
                    status_code=status,
                )
                self.mark_unavailable("invalid_credentials")
                return err
            # Bad request may indicate invalid input; not blindly fallback-worthy unless transient.
            # We mark as non-retryable so gateway can surface it (gateway may still try next if appropriate).
            return ProviderError(f"{msg}: bad request {body}".strip(), status_code=status, retryable=False)
        return ProviderError(f"{msg}: {body}".strip(), status_code=status, retryable=False)

    def _wrap_transport_error(self, exc: Exception) -> ProviderError:
        if isinstance(exc, httpx.TimeoutException):
            return ProviderTimeoutError(f"{self.name} request timed out")
        if isinstance(exc, httpx.NetworkError):
            return ProviderTimeoutError(f"{self.name} network error: {exc.__class__.__name__}")
        return ProviderError(f"{self.name} request failed: {exc.__class__.__name__}")


class GeminiProvider(BaseProvider):
    name = "Google Gemini"
    key = "gemini"

    def __init__(self, cfg: Optional[Settings] = None, timeout_seconds: Optional[float] = None):
        cfg = cfg or settings
        self.api_key = cfg.GEMINI_API_KEY
        self.model = cfg.GEMINI_MODEL
        self.api_base = cfg.GEMINI_API_BASE.rstrip("/")
        self.timeout_seconds = timeout_seconds or cfg.LLM_TIMEOUT_SECONDS
        self.priority = cfg.GEMINI_PRIORITY
        super().__init__(timeout_seconds=self.timeout_seconds)
        # Only skip obviously unusable values before a network call. Google has
        # issued additional key formats beyond the older AIza prefix, so the
        # provider response is the source of truth for authorization failures.
        if self.api_key.strip() and self._looks_obviously_invalid(self.api_key):
            self.mark_unavailable("invalid_key_format")

    @staticmethod
    def _looks_obviously_invalid(api_key: str) -> bool:
        key = (api_key or "").strip()
        return len(key) < 20 or any(c.isspace() for c in key)

    async def generate(
        self,
        prompt: str,
        *,
        system_prompt: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: int = 2048,
        response_schema: Any = None,
    ) -> ProviderResult:
        if not self.configured:
            raise ProviderConfigurationError(f"{self.name} is not configured")
        url = f"{self.api_base}/models/{self.model}:generateContent"
        headers = {"x-goog-api-key": self.api_key}
        contents = [{"role": "user", "parts": [{"text": prompt}]}]
        payload: Dict[str, Any] = {
            "contents": contents,
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_tokens,
            },
        }
        if system_prompt:
            payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}
        # Preserve JSON mode for schema-based calls (existing agents rely on this).
        if response_schema is not None:
            payload["generationConfig"]["responseMimeType"] = "application/json"
            payload["generationConfig"]["temperature"] = min(temperature, 0.2)

        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                response = await client.post(url, headers=headers, json=payload)
                response.raise_for_status()
                data = response.json()
        except httpx.HTTPStatusError as exc:
            raise self._classify_http_error(exc) from exc
        except Exception as exc:
            raise self._wrap_transport_error(exc) from exc

        try:
            text = data["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderInvalidResponseError(f"{self.name} returned an unexpected response") from exc

        usage = {}
        meta = data.get("usageMetadata") or {}
        if meta:
            usage = {
                "prompt_tokens": meta.get("promptTokenCount"),
                "completion_tokens": meta.get("candidatesTokenCount"),
                "total_tokens": meta.get("totalTokenCount"),
            }
        return ProviderResult(text=text, model=self.model, provider=self.name, usage=usage, raw=data)


class NvidiaProvider(BaseProvider):
    name = "NVIDIA Nemotron"
    key = "nvidia"

    def __init__(self, cfg: Optional[Settings] = None, timeout_seconds: Optional[float] = None):
        cfg = cfg or settings
        self.api_key = cfg.NVIDIA_API_KEY
        self.model = cfg.NVIDIA_MODEL
        self.api_base = cfg.NVIDIA_API_BASE.rstrip("/")
        self.timeout_seconds = timeout_seconds or cfg.LLM_TIMEOUT_SECONDS
        self.priority = cfg.NVIDIA_PRIORITY
        super().__init__(timeout_seconds=self.timeout_seconds)

    async def generate(
        self,
        prompt: str,
        *,
        system_prompt: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: int = 2048,
        response_schema: Any = None,
    ) -> ProviderResult:
        if not self.configured:
            raise ProviderConfigurationError(f"{self.name} is not configured")
        url = f"{self.api_base}/chat/completions"
        headers = {"Authorization": f"Bearer {self.api_key}"}
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if response_schema is not None:
            payload["response_format"] = {"type": "json_object"}
            payload["temperature"] = min(temperature, 0.2)

        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                response = await client.post(url, headers=headers, json=payload)
                response.raise_for_status()
                data = response.json()
        except httpx.HTTPStatusError as exc:
            raise self._classify_http_error(exc) from exc
        except Exception as exc:
            raise self._wrap_transport_error(exc) from exc

        try:
            text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderInvalidResponseError(f"{self.name} returned an unexpected response") from exc

        usage = data.get("usage") or {}
        normalized_usage = {
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "total_tokens": usage.get("total_tokens"),
        } if usage else {}
        return ProviderResult(text=text, model=self.model, provider=self.name, usage=normalized_usage, raw=data)


class MistralProvider(BaseProvider):
    name = "Mistral"
    key = "mistral"

    def __init__(self, cfg: Optional[Settings] = None, timeout_seconds: Optional[float] = None):
        cfg = cfg or settings
        self.api_key = cfg.MISTRAL_API_KEY
        self.model = cfg.MISTRAL_MODEL
        self.api_base = cfg.MISTRAL_API_BASE.rstrip("/")
        self.timeout_seconds = timeout_seconds or cfg.LLM_TIMEOUT_SECONDS
        self.priority = cfg.MISTRAL_PRIORITY
        super().__init__(timeout_seconds=self.timeout_seconds)

    async def generate(
        self,
        prompt: str,
        *,
        system_prompt: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: int = 2048,
        response_schema: Any = None,
    ) -> ProviderResult:
        if not self.configured:
            raise ProviderConfigurationError(f"{self.name} is not configured")
        url = f"{self.api_base}/chat/completions"
        headers = {"Authorization": f"Bearer {self.api_key}"}
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if response_schema is not None:
            payload["response_format"] = {"type": "json_object"}
            payload["temperature"] = min(temperature, 0.2)

        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                response = await client.post(url, headers=headers, json=payload)
                response.raise_for_status()
                data = response.json()
        except httpx.HTTPStatusError as exc:
            raise self._classify_http_error(exc) from exc
        except Exception as exc:
            raise self._wrap_transport_error(exc) from exc

        try:
            text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderInvalidResponseError(f"{self.name} returned an unexpected response") from exc

        usage = data.get("usage") or {}
        normalized_usage = {
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "total_tokens": usage.get("total_tokens"),
        } if usage else {}
        return ProviderResult(text=text, model=self.model, provider=self.name, usage=normalized_usage, raw=data)


class GroqProvider(BaseProvider):
    """Optional extra provider (kept for existing project compatibility)."""

    name = "Groq"
    key = "groq"

    def __init__(self, cfg: Optional[Settings] = None, timeout_seconds: Optional[float] = None):
        cfg = cfg or settings
        self.api_key = cfg.GROQ_API_KEY
        self.model = cfg.GROQ_MODEL
        self.api_base = "https://api.groq.com/openai/v1"
        self.timeout_seconds = timeout_seconds or cfg.LLM_TIMEOUT_SECONDS
        self.priority = cfg.GROQ_PRIORITY
        super().__init__(timeout_seconds=self.timeout_seconds)

    async def generate(
        self,
        prompt: str,
        *,
        system_prompt: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: int = 2048,
        response_schema: Any = None,
    ) -> ProviderResult:
        if not self.configured:
            raise ProviderConfigurationError(f"{self.name} is not configured")
        url = f"{self.api_base}/chat/completions"
        headers = {"Authorization": f"Bearer {self.api_key}"}
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": min(temperature, 0.2) if response_schema is not None else temperature,
            "max_tokens": max_tokens,
        }
        if response_schema is not None:
            payload["response_format"] = {"type": "json_object"}
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                response = await client.post(url, headers=headers, json=payload)
                response.raise_for_status()
                data = response.json()
        except httpx.HTTPStatusError as exc:
            raise self._classify_http_error(exc) from exc
        except Exception as exc:
            raise self._wrap_transport_error(exc) from exc
        try:
            text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderInvalidResponseError(f"{self.name} returned an unexpected response") from exc
        usage = data.get("usage") or {}
        return ProviderResult(text=text, model=self.model, provider=self.name, usage=usage, raw=data)


class ProviderRegistry:
    """Registry that manages configured providers and their status."""

    def __init__(self, cfg: Optional[Settings] = None, providers: Optional[Sequence[BaseProvider]] = None):
        self._cfg = cfg or settings
        if providers is None:
            providers = self._default_providers(self._cfg)
        # Sort by priority (primary first)
        self._providers: List[BaseProvider] = sorted(list(providers), key=lambda p: getattr(p, "priority", 100))

    @staticmethod
    def _default_providers(cfg: Settings) -> List[BaseProvider]:
        # Required providers: Gemini, NVIDIA Nemotron, Mistral.
        # Groq kept as optional extra for backward compatibility; it is placed after the required three.
        return [
            GeminiProvider(cfg),
            NvidiaProvider(cfg),
            MistralProvider(cfg),
            GroqProvider(cfg),
        ]

    @property
    def providers(self) -> List[BaseProvider]:
        return list(self._providers)

    def get(self, key: str) -> Optional[BaseProvider]:
        key_norm = (key or "").strip().lower()
        for provider in self._providers:
            if provider.key == key_norm or provider.name.lower() == key_norm:
                return provider
        return None

    def ordered(self, preferred_provider: Optional[str] = None) -> List[BaseProvider]:
        providers = self.providers
        if not preferred_provider:
            return providers
        preferred = self.get(preferred_provider)
        if preferred is None:
            return providers
        return [preferred] + [p for p in providers if p is not preferred]

    def status(self) -> List[Dict[str, Any]]:
        return [p.status() for p in self._providers]

    def configured_providers(self) -> List[BaseProvider]:
        return [p for p in self._providers if p.configured]

    def available_providers(self) -> List[BaseProvider]:
        return [p for p in self._providers if p.available]

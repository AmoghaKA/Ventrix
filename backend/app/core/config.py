from typing import Any, Dict, List

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables.

    Secret values (API keys, DB credentials, secret keys) are loaded from the
    environment/.env and must never be logged or returned by API endpoints.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_NAME: str = "Ventrix"
    APP_VERSION: str = "0.1.0"
    DEBUG: bool = False

    SECRET_KEY: str = "dev-secret-change-in-production"

    # LLM provider credentials (backend-only; never expose to frontend)
    GEMINI_API_KEY: str = ""
    NVIDIA_API_KEY: str = ""
    MISTRAL_API_KEY: str = ""
    GROQ_API_KEY: str = ""

    # Provider model names (configurable)
    GEMINI_MODEL: str = "gemini-2.5-flash"
    NVIDIA_MODEL: str = "meta/llama-3.1-70b-instruct"
    MISTRAL_MODEL: str = "mistral-large-latest"
    GROQ_MODEL: str = "llama-3.1-8b-instant"

    # Provider API endpoints (configurable; official/default endpoints)
    GEMINI_API_BASE: str = "https://generativelanguage.googleapis.com/v1beta"
    NVIDIA_API_BASE: str = "https://integrate.api.nvidia.com/v1"
    MISTRAL_API_BASE: str = "https://api.mistral.ai/v1"

    # Provider priority (lower = tried first). Gemini remains first when its key
    # is valid; fast Groq is preferred before the heavier NVIDIA/Mistral models.
    GEMINI_PRIORITY: int = 1
    GROQ_PRIORITY: int = 2  # fast fallback; not part of required fallback chain
    NVIDIA_PRIORITY: int = 3
    MISTRAL_PRIORITY: int = 4

    # LLM gateway behavior
    LLM_TIMEOUT_SECONDS: float = 12.0
    LLM_MAX_RETRIES: int = 0
    LLM_RETRY_BACKOFF_SECONDS: float = 0.2
    LLM_MOCK_MODE: bool = True
    # Financial extraction is deterministic; LLM interpretation is optional and
    # disabled by default so report generation does not wait on a slow model.
    FINANCIAL_LLM_ENABLED: bool = False

    # Supabase (backend only - never expose service role key to frontend)
    SUPABASE_URL: str = ""
    SUPABASE_ANON_KEY: str = ""
    SUPABASE_SERVICE_ROLE_KEY: str = ""
    SUPABASE_DATABASE_URL: str = ""

    DATABASE_URL: str = "sqlite:///./ventrix.db"

    @property
    def database_url(self) -> str:
        url = self.SUPABASE_DATABASE_URL or self.DATABASE_URL
        if url.startswith("postgres://"):
            url = url.replace("postgres://", "postgresql://", 1)
        return url

    WORKFLOW_MAX_RETRIES: int = 2
    WORKFLOW_RETRY_BACKOFF_SECONDS: float = 0.05
    WORKFLOW_MAX_PAGES: int = 5

    MAX_ANALYSES: int = 10

    CORS_ORIGINS: str = "http://localhost:3000,http://127.0.0.1:3000"

    @field_validator("LLM_TIMEOUT_SECONDS")
    @classmethod
    def _timeout_positive(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("LLM_TIMEOUT_SECONDS must be greater than 0")
        return value

    @field_validator("LLM_MAX_RETRIES")
    @classmethod
    def _retries_non_negative(cls, value: int) -> int:
        if value < 0:
            raise ValueError("LLM_MAX_RETRIES must be 0 or greater")
        return value

    @field_validator("MAX_ANALYSES")
    @classmethod
    def _max_analyses_positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("MAX_ANALYSES must be at least 1")
        return value

    @model_validator(mode="after")
    def _validate_provider_priorities(self) -> "Settings":
        # Ensure the three required providers have distinct priorities.
        priorities = {
            "gemini": self.GEMINI_PRIORITY,
            "nvidia": self.NVIDIA_PRIORITY,
            "mistral": self.MISTRAL_PRIORITY,
        }
        if len(set(priorities.values())) != len(priorities):
            raise ValueError("GEMINI_PRIORITY, NVIDIA_PRIORITY, and MISTRAL_PRIORITY must be distinct")
        return self

    @property
    def cors_origins_list(self) -> List[str]:
        return [item.strip() for item in self.CORS_ORIGINS.split(",") if item.strip()]

    def safe_summary(self) -> Dict[str, Any]:
        """Non-sensitive configuration summary safe for logs/status endpoints."""
        return {
            "app_name": self.APP_NAME,
            "app_version": self.APP_VERSION,
            "debug": self.DEBUG,
            "llm_timeout_seconds": self.LLM_TIMEOUT_SECONDS,
            "llm_max_retries": self.LLM_MAX_RETRIES,
            "llm_mock_mode": self.LLM_MOCK_MODE,
            "max_analyses": self.MAX_ANALYSES,
            "providers": {
                "gemini": {"configured": bool(self.GEMINI_API_KEY), "model": self.GEMINI_MODEL, "priority": self.GEMINI_PRIORITY},
                "nvidia": {"configured": bool(self.NVIDIA_API_KEY), "model": self.NVIDIA_MODEL, "priority": self.NVIDIA_PRIORITY},
                "mistral": {"configured": bool(self.MISTRAL_API_KEY), "model": self.MISTRAL_MODEL, "priority": self.MISTRAL_PRIORITY},
                "groq": {"configured": bool(self.GROQ_API_KEY), "model": self.GROQ_MODEL, "priority": self.GROQ_PRIORITY},
            },
        }


settings = Settings()

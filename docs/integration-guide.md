# Integration Guide

## Frontend to Backend

The frontend uses `frontend/lib/api.ts` for all backend communication. The API base URL is controlled by `NEXT_PUBLIC_API_BASE_URL`.

## Running Locally

1. Start the backend on `http://localhost:8000`.
2. Start the frontend on `http://localhost:3000`.
3. Create an analysis in the UI.
4. Open the analysis monitoring page.
5. Start the workflow.
6. Review agent outputs, verification, evidence, and the investor report.

## Workflow Integration

The frontend polls workflow status, agent statuses, and activity logs. Report retrieval and PDF download use the report endpoints. Evidence Explorer uses the evidence search endpoint.

## LLM Gateway Integration (for agent developers)

All LLM calls must go through the central gateway. Agents must not initialize provider SDK clients or read API keys directly.

### Canonical import

```python
from app.llm.gateway import llm_gateway
```

### Basic call

```python
response = await llm_gateway.generate(
    prompt="Analyze the startup's revenue model...",
    system_prompt="You are a financial due diligence analyst.",
    temperature=0.2,
    max_tokens=1500,
)
# Normalized response
print(response.provider)        # e.g. "Google Gemini"
print(response.model)           # configured model name
print(response.generated_text)  # model output
print(response.request_id)      # trace id
print(response.latency)         # seconds
print(response.fallback_used)   # True if a fallback provider handled it
```

### Structured JSON output (used by existing agents)

```python
from pydantic import BaseModel
from app.llm.gateway import llm_gateway

class MyOutput(BaseModel):
    summary: str

response = await llm_gateway.generate(
    prompt="Return JSON...",
    agent_name="Financial Agent",
    response_schema=MyOutput,
)
parsed: MyOutput = response.parsed
```

### Error handling

```python
from app.llm.gateway import LLMGatewayError, llm_gateway

try:
    response = await llm_gateway.generate(prompt="...")
except LLMGatewayError as exc:
    # All configured providers failed (or request was invalid for provider).
    # Log/return a structured error; do not fabricate AI output.
    ...
```

### Operational endpoints (safe, no secrets)

- `GET /api/llm/providers` - provider configuration/availability status
- `GET /api/llm/health` - gateway health and fallback chain
- `GET /api/llm/usage` - LLM usage metrics and analysis usage
- `GET /api/llm/fallback-history` - recent fallback events

## Adding a New Provider

1. Add credentials/model/endpoint/priority settings in `backend/app/core/config.py`.
2. Implement a provider class in `backend/app/core/provider_registry.py` extending `BaseProvider`.
   - implement `generate(prompt, system_prompt, temperature, max_tokens, response_schema)`
   - map HTTP/auth/rate-limit/timeout/service errors to the typed provider errors
3. Register the provider in `ProviderRegistry._default_providers()`.
4. Add tests with mocked responses in `backend/tests/`.
5. Update `.env.example` and docs.

## Troubleshooting

- **Provider not configured**: set the API key in `backend/.env` (see `.env.example`). Restart the backend.
- **Invalid credentials (401/403)**: the gateway marks the provider unavailable for the process and falls back to the next provider.
- **Rate limit (429)**: gateway retries with exponential backoff, then falls back.
- **Timeout/network/5xx**: gateway retries with exponential backoff, then falls back.
- **All providers failed**: check `/api/llm/health`, `/api/llm/providers`, and `/api/llm/fallback-history` for safe diagnostics.
- **Mock mode**: set `LLM_MOCK_MODE=True` for local development without real API calls. Mock responses are synthetic and should not be used as real analysis output.

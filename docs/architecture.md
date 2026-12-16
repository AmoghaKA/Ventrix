# Ventrix Architecture

## Overview

Ventrix is a full-stack startup due diligence platform. The frontend is a Next.js application. The backend is a FastAPI service backed by SQLite and SQLAlchemy. LangGraph orchestrates the due diligence workflow.

## Backend Components

- `app/main.py`: FastAPI application, CORS, startup database initialization, router registration.
- `app/api/__init__.py`: REST endpoints for analyses, evidence, agents, workflows, verification, reports, and system status.
- `app/api/llm.py`: Safe LLM gateway operational endpoints (`/api/llm/*`).
- `app/agents/`: Financial, Marketing, Legal, Verification, and Controller agents.
- `app/data/`: Public data retrieval, extraction, caching, and evidence storage.
- `app/workflows/`: LangGraph workflow, controller orchestration, report generation, and background execution.
- `app/core/config.py`: Environment-backed configuration and validation (no secrets logged).
- `app/core/provider_registry.py`: LLM provider registry (Gemini, NVIDIA Nemotron, Mistral) with consistent interface and status reporting.
- `app/core/llm_gateway.py`: Central LLM gateway with retries, fallback, normalization, and structured errors.
- `app/core/usage_manager.py`: LLM usage tracking persistence and analysis submission limit enforcement.
- `app/llm/gateway.py`: Compatibility re-export for existing imports; delegates to `app.core.llm_gateway`.
- `app/db/models.py`: SQLAlchemy models for analyses, startups, evidence, workflows, statuses, logs, checkpoints, cache entries, usage limits, and LLM usage records.

## LLM Gateway Flow

1. Agent calls `llm_gateway.generate(...)` (central gateway only).
2. Gateway validates input (no blind calls on invalid input).
3. Gateway selects provider in priority order: **Gemini (primary)** -> **NVIDIA Nemotron (secondary)** -> **Mistral (fallback)**.
4. For each provider:
   - skip if not configured/unavailable (record reason)
   - call provider with timeout
   - on transient failure (429/timeout/5xx/network/invalid provider response): retry with exponential backoff, then fallback
   - on invalid credentials (401/403): mark provider unavailable and fallback
   - on success: normalize response and record usage/latency/provider
5. If all providers fail: return structured `LLMGatewayError` (no fabricated output).

## Normalized LLM Response

Successful responses include:
- `success`
- `provider`
- `model`
- `generated_text`
- `request_id`
- `usage` (token counts when available)
- `latency` (seconds)
- `fallback_used`
- `fallback_history` (request-scoped)

## Workflow

1. Create an analysis.
2. Start the workflow.
3. Retrieve or reuse public evidence.
4. Run Financial, Marketing, and Legal agents in parallel.
5. Run the Verification Agent.
6. Generate the comprehensive investor report.
7. Persist statuses, logs, checkpoints, and report.
8. Retrieve or download the report.

## Data Flow

The frontend calls FastAPI endpoints only. LLM provider credentials remain in backend environment variables. Agent findings reference stored evidence IDs. Missing information is reported explicitly instead of estimated.

## Security

- API keys are backend-only and loaded from environment variables.
- No secrets are returned by API endpoints or written to logs.
- CORS origins are configured through `CORS_ORIGINS`.
- Inputs are validated with Pydantic schemas/settings.
- Errors are handled without exposing internal details.

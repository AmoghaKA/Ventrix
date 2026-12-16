"""LLM gateway operational endpoints (safe, no secrets)."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.auth import get_current_user_id
from app.core.config import settings
from app.core.usage_manager import llm_usage_manager
from app.db.session import get_db
from app.llm.gateway import llm_gateway

router = APIRouter(prefix="/llm", tags=["llm"])


@router.get("/providers")
def get_llm_providers():
    """List configured LLM providers and safe status information."""
    providers = llm_gateway.provider_status()
    # Only expose safe fields
    safe = []
    for p in providers:
        safe.append(
            {
                "key": p.get("key"),
                "name": p.get("name"),
                "model": p.get("model"),
                "configured": bool(p.get("configured")),
                "available": bool(p.get("available")),
                "priority": p.get("priority"),
                "last_error": p.get("last_error"),
                "usage_count": p.get("usage_count", 0),
            }
        )
    return {
        "providers": safe,
        "priority_order": [p["name"] for p in sorted(safe, key=lambda x: (x.get("priority") or 999))],
    }


@router.get("/health")
def get_llm_health():
    """Gateway health/configuration status (no external paid calls)."""
    providers = llm_gateway.provider_status()
    configured = [p for p in providers if p.get("configured")]
    available = [p for p in providers if p.get("available")]
    # Required provider chain status
    required_keys = {"gemini", "nvidia", "mistral"}
    required = [p for p in providers if p.get("key") in required_keys]
    return {
        "status": "ok" if available else "degraded",
        "mock_mode": settings.LLM_MOCK_MODE,
        "configured_provider_count": len(configured),
        "available_provider_count": len(available),
        "required_providers": [
            {
                "key": p.get("key"),
                "name": p.get("name"),
                "configured": bool(p.get("configured")),
                "available": bool(p.get("available")),
                "priority": p.get("priority"),
            }
            for p in sorted(required, key=lambda x: (x.get("priority") or 999))
        ],
        "fallback_chain": [
            p.get("name")
            for p in sorted(required, key=lambda x: (x.get("priority") or 999))
        ],
    }


@router.get("/usage")
def get_llm_usage(
    db: Session = Depends(get_db),
    user_id=Depends(get_current_user_id),
):
    """LLM usage metrics and analysis usage (safe)."""
    summary = llm_usage_manager.get_usage_summary(db=db)
    # Also include gateway in-memory counters (source of truth during runtime)
    summary["gateway_runtime"] = llm_gateway.usage()
    # Do not expose user_id details beyond scope; usage manager handles it.
    return summary


@router.get("/fallback-history")
def get_llm_fallback_history():
    """Recent provider fallback events (no secrets)."""
    history = llm_gateway.fallback_history()
    # Return most recent first, limit to avoid huge payloads.
    items = list(reversed(history[-100:]))
    return {
        "count": len(items),
        "events": items,
    }

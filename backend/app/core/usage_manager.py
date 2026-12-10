"""Usage tracking for Ventrix.

Includes:
- LLMUsageManager: tracks LLM request/provider/token/latency/fallback usage and
  persists records to SQLite.
- UsageLimitManager: enforces the maximum analysis submission limit (10 by default).

The analysis limit applies to analysis submissions/workflow starts, not to
individual LLM requests or agent calls within a permitted analysis.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import LLMUsageRecord, UsageLimit
from app.db.session import SessionLocal

logger = logging.getLogger("ventrix.usage")

_manager_lock = threading.Lock()


class UsageLimitExceeded(Exception):
    """Raised when the VENTRIX analysis limit has been reached."""


class UsageLimitManager:
    """Tracks and enforces the maximum number of analysis submissions.

    Scope can be global or per-user. This limit is for analysis submissions only.
    """

    def __init__(self, max_analyses: Optional[int] = None, scope: str = "global", scope_id: Optional[str] = None):
        self.max_analyses = max_analyses if max_analyses is not None else settings.MAX_ANALYSES
        self.scope = scope
        self.scope_id = scope_id

    def _get_or_create_row(self, db: Session) -> UsageLimit:
        row = (
            db.query(UsageLimit)
            .filter(UsageLimit.scope == self.scope, UsageLimit.scope_id == self.scope_id)
            .with_for_update()
            .first()
        )
        if row is None:
            row = UsageLimit(
                scope=self.scope,
                scope_id=self.scope_id,
                max_analyses=self.max_analyses,
                used_analyses=0,
                reserved_count=0,
            )
            db.add(row)
            db.flush()
        if row.max_analyses != self.max_analyses:
            row.max_analyses = self.max_analyses
        return row

    def get_usage(self, db: Session) -> Dict[str, Any]:
        with _manager_lock:
            with db.begin():
                row = self._get_or_create_row(db)
                completed = row.used_analyses or 0
                reserved = row.reserved_count or 0
                remaining = max(0, row.max_analyses - completed - reserved)
                return {
                    "scope": self.scope,
                    "scope_id": self.scope_id,
                    "max_analyses": row.max_analyses,
                    "completed_analyses": completed,
                    "reserved_analyses": reserved,
                    "remaining_analyses": remaining,
                    "limit_reached": completed + reserved >= row.max_analyses,
                }

    def can_start_analysis(self, db: Session) -> bool:
        usage = self.get_usage(db)
        return not usage["limit_reached"]

    def reserve_analysis(self, db: Session) -> None:
        with _manager_lock:
            with db.begin():
                row = self._get_or_create_row(db)
                if (row.used_analyses or 0) + (row.reserved_count or 0) >= row.max_analyses:
                    raise UsageLimitExceeded(
                        f"Maximum analysis limit of {row.max_analyses} successful runs has been reached."
                    )
                row.reserved_count = (row.reserved_count or 0) + 1

    def complete_analysis(self, db: Session, success: bool) -> None:
        with _manager_lock:
            with db.begin():
                row = self._get_or_create_row(db)
                if (row.reserved_count or 0) > 0:
                    row.reserved_count -= 1
                if success:
                    row.used_analyses = (row.used_analyses or 0) + 1

    # Compatibility aliases
    def check_and_reserve(self, db: Session) -> None:
        self.reserve_analysis(db)

    def release(self, db: Session, success: bool) -> None:
        self.complete_analysis(db, success)

    def check_limit(self, db: Session) -> bool:
        return self.can_start_analysis(db)

    def increment(self, db: Session) -> None:
        self.reserve_analysis(db)

    def decrement(self, db: Session, success: bool = False) -> None:
        self.complete_analysis(db, success)


class LLMUsageManager:
    """Tracks LLM usage in memory and persists request records to SQLite."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._totals = {
            "total_requests": 0,
            "successful_requests": 0,
            "failed_requests": 0,
            "fallback_count": 0,
            "total_latency_seconds": 0.0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }
        self._providers: Dict[str, Dict[str, Any]] = {}

    def record_llm_request(
        self,
        *,
        request_id: str,
        provider: str,
        model: str = "",
        success: bool,
        latency_seconds: float = 0.0,
        usage: Optional[Dict[str, Any]] = None,
        fallback_used: bool = False,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        usage = usage or {}
        prompt_tokens = _safe_int(usage.get("prompt_tokens"))
        completion_tokens = _safe_int(usage.get("completion_tokens"))
        total_tokens = _safe_int(usage.get("total_tokens"))

        with self._lock:
            self._totals["total_requests"] += 1
            if success:
                self._totals["successful_requests"] += 1
            else:
                self._totals["failed_requests"] += 1
            if fallback_used:
                self._totals["fallback_count"] += 1
            self._totals["total_latency_seconds"] += float(latency_seconds or 0.0)
            self._totals["prompt_tokens"] += prompt_tokens
            self._totals["completion_tokens"] += completion_tokens
            self._totals["total_tokens"] += total_tokens

            p = self._providers.setdefault(provider, self._empty_provider())
            p["requests"] += 1
            p["successful"] += 1 if success else 0
            p["failed"] += 0 if success else 1
            p["total_latency_seconds"] += float(latency_seconds or 0.0)
            p["prompt_tokens"] += prompt_tokens
            p["completion_tokens"] += completion_tokens
            p["total_tokens"] += total_tokens
            p["last_model"] = model
            p["last_used_at"] = datetime.now(timezone.utc).isoformat()

        self._persist_record(
            request_id=request_id,
            provider=provider,
            model=model,
            success=success,
            latency_seconds=latency_seconds,
            prompt_tokens=prompt_tokens if prompt_tokens else None,
            completion_tokens=completion_tokens if completion_tokens else None,
            total_tokens=total_tokens if total_tokens else None,
            fallback_used=fallback_used,
            metadata=metadata or {},
        )

    def get_usage_summary(self, db: Optional[Session] = None) -> Dict[str, Any]:
        with self._lock:
            summary = {
                **self._totals,
                "providers": {k: dict(v) for k, v in self._providers.items()},
            }
        # Include analysis usage snapshot (does not count LLM requests).
        try:
            if db is not None:
                summary["analysis_usage"] = UsageLimitManager().get_usage(db)
            else:
                session = SessionLocal()
                try:
                    summary["analysis_usage"] = UsageLimitManager().get_usage(session)
                finally:
                    session.close()
        except Exception:
            summary["analysis_usage"] = {"error": "unavailable"}
        return summary

    def get_provider_usage(self) -> Dict[str, Any]:
        with self._lock:
            return {k: dict(v) for k, v in self._providers.items()}

    @staticmethod
    def _empty_provider() -> Dict[str, Any]:
        return {
            "requests": 0,
            "successful": 0,
            "failed": 0,
            "total_latency_seconds": 0.0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "last_model": "",
            "last_used_at": None,
        }

    def _persist_record(self, **kwargs: Any) -> None:
        session = SessionLocal()
        try:
            record = LLMUsageRecord(
                request_id=kwargs["request_id"],
                provider=kwargs["provider"],
                model=kwargs.get("model") or "",
                success=1 if kwargs.get("success") else 0,
                latency_seconds=float(kwargs.get("latency_seconds") or 0.0),
                prompt_tokens=kwargs.get("prompt_tokens"),
                completion_tokens=kwargs.get("completion_tokens"),
                total_tokens=kwargs.get("total_tokens"),
                fallback_used=1 if kwargs.get("fallback_used") else 0,
                meta=kwargs.get("metadata") or {},
            )
            session.add(record)
            session.commit()
        except Exception:
            session.rollback()
            logger.debug("Failed to persist LLM usage record", exc_info=True)
        finally:
            session.close()


def _safe_int(value: Any) -> int:
    try:
        if value is None:
            return 0
        return int(value)
    except (TypeError, ValueError):
        return 0


llm_usage_manager = LLMUsageManager()

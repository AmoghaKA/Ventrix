from typing import Any, Dict, Optional

from app.core.config import settings
from app.core.logging import logger
from app.workflows.report import generate_report_pdf

DEFAULT_REPORT_BUCKET = "ventrix-reports"

# Kept as a module-level seam so callers/tests can inject a client factory while
# the optional Supabase package remains a lazy import at runtime.
create_client: Optional[Any] = None


def build_report_storage_path(analysis_id: int) -> str:
    return f"analyses/{analysis_id}/ventrix-report-analysis-{analysis_id}.pdf"


def upload_report_pdf_to_supabase(
    report: Dict[str, Any],
    analysis_id: int,
    *,
    analysis: Optional[Any] = None,
    startup: Optional[Any] = None,
    bucket_name: str = DEFAULT_REPORT_BUCKET,
) -> Optional[str]:
    if not report:
        return None

    supabase_url = (settings.SUPABASE_URL or "").strip()
    service_role_key = (settings.SUPABASE_SERVICE_ROLE_KEY or "").strip()
    if not supabase_url or not service_role_key:
        logger.debug(
            "Skipping Supabase report PDF upload for analysis %s: Supabase storage credentials not configured.",
            analysis_id,
        )
        return None

    client_factory = create_client
    if client_factory is None:
        try:
            from supabase import create_client as client_factory
        except Exception:
            logger.warning(
                "Skipping Supabase report PDF upload for analysis %s: supabase package is not installed.",
                analysis_id,
            )
            return None

    try:
        pdf_bytes = generate_report_pdf(report, analysis=analysis, startup=startup)
        storage_path = build_report_storage_path(analysis_id)
        client = client_factory(supabase_url, service_role_key)
        client.storage.from_(bucket_name).upload(
            path=storage_path,
            file=pdf_bytes,
            file_options={
                "content-type": "application/pdf",
                "x-upsert": "true",
            },
        )
        return storage_path
    except Exception:
        logger.warning(
            "Failed to upload report PDF to Supabase Storage for analysis %s.",
            analysis_id,
            exc_info=True,
        )
        return None

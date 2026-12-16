from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import List, Optional
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.data.extraction import (
    ExtractionFailure,
    extract_source_detailed,
)
from app.data.retrieval import RetrievalReport
from app.db.models import (
    Analysis,
    DocumentExtractionFailure,
    Evidence,
    Startup,
)


@dataclass
class StoreResult:
    total_sources: int = 0
    stored: int = 0
    updated: int = 0
    skipped: int = 0
    extraction_failures: List[ExtractionFailure] = field(default_factory=list)


@dataclass
class SearchResult:
    total: int
    items: List[Evidence]


def canonical_website(website: str) -> str:
    value = (website or "").strip()
    if not value:
        raise ValueError("A website URL is required")
    if "://" not in value:
        value = f"https://{value}"

    parsed = urlsplit(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("A valid http or https website URL is required")
    if parsed.username or parsed.password:
        raise ValueError("Website URLs containing credentials are not supported")

    host = parsed.hostname.lower()
    host = f"[{host}]" if ":" in host else host
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("The website URL contains an invalid port") from exc

    netloc = f"{host}:{port}" if port else host
    path = parsed.path.rstrip("/")
    return urlunsplit((parsed.scheme.lower(), netloc, path, "", ""))


class EvidenceStore:
    def __init__(self, db: Session) -> None:
        self.db = db

    def ensure_startup(
        self,
        name: str,
        website: str,
        *,
        industry: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> Startup:
        canonical = canonical_website(website)
        # Website is globally unique, so look it up without scoping by user first.
        startup = (
            self.db.query(Startup)
            .filter(Startup.website == canonical)
            .one_or_none()
        )

        if startup is None:
            startup = Startup(
                name=name.strip(),
                website=canonical,
                industry=industry.strip() if industry else None,
                user_id=user_id,
            )
            self.db.add(startup)
            try:
                self.db.flush()
            except IntegrityError:
                # Another transaction may have created it concurrently; reuse it.
                self.db.rollback()
                startup = (
                    self.db.query(Startup)
                    .filter(Startup.website == canonical)
                    .one_or_none()
                )
                if startup is None:
                    raise
            return startup

        if industry and not startup.industry:
            startup.industry = industry.strip()
            self.db.flush()

        if user_id is not None and startup.user_id is None:
            startup.user_id = user_id
            self.db.flush()

        return startup

    def store_report(
        self,
        analysis: Analysis,
        startup: Startup,
        report: RetrievalReport,
    ) -> StoreResult:
        result = StoreResult(total_sources=len(report.sources))
        # Track records seen in this run so duplicate source URLs in the same
        # report don't trigger UNIQUE(analysis_id, source_url) conflicts when
        # autoflush is disabled.
        pending_by_url: dict[str, Evidence] = {}
        pending_failures_by_url: dict[str, DocumentExtractionFailure] = {}
        seen_urls: set[str] = set()

        for source in report.sources:
            source_url = (source.final_url or source.url).strip()
            if source_url in seen_urls:
                result.skipped += 1
                continue
            seen_urls.add(source_url)

            extraction = extract_source_detailed(source)
            if isinstance(extraction, ExtractionFailure):
                result.extraction_failures.append(extraction)
                result.skipped += 1
                existing_failure = pending_failures_by_url.get(source_url)
                if existing_failure is None:
                    existing_failure = (
                        self.db.query(DocumentExtractionFailure)
                        .filter(
                            DocumentExtractionFailure.analysis_id == analysis.id,
                            DocumentExtractionFailure.source_url == source_url,
                        )
                        .one_or_none()
                    )
                if existing_failure is None:
                    failure_row = DocumentExtractionFailure(
                        user_id=analysis.user_id,
                        startup_id=startup.id,
                        analysis_id=analysis.id,
                        source_url=source_url,
                        document_name=extraction.document_name,
                        failure_stage=extraction.failure_stage,
                        error_category=extraction.error_category,
                        description=extraction.description,
                    )
                    self.db.add(failure_row)
                    pending_failures_by_url[source_url] = failure_row
                else:
                    existing_failure.user_id = analysis.user_id
                    existing_failure.startup_id = startup.id
                    existing_failure.document_name = extraction.document_name
                    existing_failure.failure_stage = extraction.failure_stage
                    existing_failure.error_category = extraction.error_category
                    existing_failure.description = extraction.description
                    pending_failures_by_url[source_url] = existing_failure
                continue

            extracted = extraction
            previous_failure = (
                self.db.query(DocumentExtractionFailure)
                .filter(
                    DocumentExtractionFailure.analysis_id == analysis.id,
                    DocumentExtractionFailure.source_url == source_url,
                )
                .one_or_none()
            )
            if previous_failure is not None:
                self.db.delete(previous_failure)

            existing = pending_by_url.get(source_url)
            if existing is None:
                existing = (
                    self.db.query(Evidence)
                    .filter(
                        Evidence.analysis_id == analysis.id,
                        Evidence.source_url == source_url,
                    )
                    .one_or_none()
                )

            if existing is None:
                evidence = Evidence(
                    user_id=analysis.user_id,
                    startup_id=startup.id,
                    analysis_id=analysis.id,
                    source_url=source_url,
                    source_title=extracted.source_title,
                    source_category=extracted.source_category,
                    extracted_information=extracted.extracted_information,
                    raw_text=extracted.raw_text,
                    publication_date=extracted.publication_date,
                    verification_status="verified",
                    related_agent=extracted.related_agent,
                    findings=extracted.findings,
                    source_metadata=extracted.source_metadata,
                    content_hash=extracted.content_hash,
                )
                self.db.add(evidence)
                pending_by_url[source_url] = evidence
                result.stored += 1
            else:
                content_changed = existing.content_hash != extracted.content_hash
                existing.user_id = analysis.user_id
                existing.startup_id = startup.id
                existing.source_title = extracted.source_title
                existing.source_category = extracted.source_category
                existing.extracted_information = extracted.extracted_information
                existing.raw_text = extracted.raw_text
                existing.publication_date = extracted.publication_date
                existing.retrieval_date = datetime.now(timezone.utc).replace(tzinfo=None)
                existing.related_agent = extracted.related_agent
                existing.findings = extracted.findings
                existing.source_metadata = extracted.source_metadata
                existing.content_hash = extracted.content_hash
                if content_changed:
                    existing.verification_status = "verified"
                pending_by_url[source_url] = existing
                result.updated += 1

        self.db.flush()
        return result

    def get(self, evidence_id: int) -> Optional[Evidence]:
        return self.db.get(Evidence, evidence_id)

    def search(
        self,
        *,
        user_id: Optional[str] = None,
        analysis_id: Optional[int] = None,
        startup_id: Optional[int] = None,
        query: Optional[str] = None,
        category: Optional[str] = None,
        verification_status: Optional[str] = None,
        related_agent: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> SearchResult:
        filters = []
        if user_id is not None:
            filters.append(Evidence.user_id == user_id)
        if analysis_id is not None:
            filters.append(Evidence.analysis_id == analysis_id)
        if startup_id is not None:
            filters.append(Evidence.startup_id == startup_id)
        if category:
            filters.append(Evidence.source_category == category)
        if verification_status:
            filters.append(Evidence.verification_status == verification_status)
        if related_agent:
            filters.append(Evidence.related_agent == related_agent)
        if query and query.strip():
            term = f"%{query.strip()}%"
            filters.append(
                or_(
                    Evidence.source_title.ilike(term),
                    Evidence.source_url.ilike(term),
                    Evidence.extracted_information.ilike(term),
                    Evidence.raw_text.ilike(term),
                )
            )

        base_query = self.db.query(Evidence)
        if filters:
            base_query = base_query.filter(*filters)

        total = base_query.count()
        items = (
            base_query.order_by(
                Evidence.retrieval_date.desc(),
                Evidence.id.desc(),
            )
            .offset(offset)
            .limit(limit)
            .all()
        )
        return SearchResult(total=total, items=items)

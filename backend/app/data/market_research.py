"""Collect short, traceable market evidence from public search results.

The Marketing Agent is deliberately evidence-backed: it reports UNKNOWN when
the evidence set contains no market facts. Most analyses only have a company
homepage and a settings page, so the agent has nothing to analyse. This module
adds real, source-linked market snippets to the evidence set before an agent
run. It stores only what a public search result actually says; no facts are
invented and every snippet keeps its source URL and title.
"""

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from sqlalchemy.orm import Session

from app.core.logging import logger
from app.data.retrieval import (
    PublicDataRetriever,
    UnsafeURLError,
    normalize_request_url,
)
from app.db.models import Analysis, Evidence, Startup

SEARCH_ENDPOINT = "https://lite.duckduckgo.com/lite/"
# The lite endpoint serves a bot-challenge page to unknown user agents. A
# standard browser token is required to receive the public results page.
SEARCH_USER_AGENT = "Mozilla/5.0"


@dataclass(frozen=True)
class MarketSnippet:
    """A market fact quoted from a public search result."""

    url: str
    title: str
    snippet: str


# Terms that make a result useful for market due diligence. A single hit is
# enough: the agent still decides which dimension each snippet supports.
_RELEVANT_TERMS = (
    "market",
    "industry",
    "competitor",
    "competition",
    "competitive",
    "customer",
    "demand",
    "growth",
    "forecast",
    "projected",
    "trend",
    "adoption",
    "share",
    "pricing",
    "segment",
    "regulat",
    "expansion",
    "revenue",
    "retail",
    "ecommerce",
    "e-commerce",
    "risk",
)


class _SearchResultParser(HTMLParser):
    """Pair DuckDuckGo lite result links with their snippets."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: List[Tuple[str, str, str]] = []
        self._href = ""
        self._in_link = False
        self._in_snippet = False
        self._title_parts: List[str] = []
        self._snippet_parts: List[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        attributes = {name.lower(): (value or "") for name, value in attrs}
        classes = attributes.get("class", "").lower().split()
        if tag == "a" and "result-link" in classes:
            self._href = attributes.get("href", "")
            self._title_parts = []
            self._in_link = True
        elif tag == "td" and "result-snippet" in classes:
            self._snippet_parts = []
            self._in_snippet = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._in_link:
            self._in_link = False
        elif tag == "td" and self._in_snippet:
            self._in_snippet = False
            title = " ".join("".join(self._title_parts).split())
            snippet = " ".join("".join(self._snippet_parts).split())
            if title and snippet:
                self.results.append((self._href, title, snippet))

    def handle_data(self, data: str) -> None:
        if self._in_link:
            self._title_parts.append(data)
        elif self._in_snippet:
            self._snippet_parts.append(data)


def build_queries(
    *,
    startup_name: str,
    industry: str = "",
    website: str = "",
) -> List[str]:
    """Build a small set of targeted, deterministic research queries."""

    name = (startup_name or "").strip().strip('"')
    queries: List[str] = []

    if name:
        queries.append(f'"{name}" market competitors industry trends growth')

    sector = (industry or "").strip()
    if sector and sector.casefold() != name.casefold():
        queries.append(f'"{name}" {sector} market growth customer trends'.strip())
    else:
        try:
            host = (urlsplit(website).hostname or "").strip()
        except ValueError:
            host = ""
        if host:
            queries.append(f'"{name}" {host} market share competitors')

    if name:
        queries.append(
            f'"{name}" competitive advantage differentiation positioning'
        )

    return queries[:3]


def _resolve_result_url(href: str) -> Optional[str]:
    """Decode a search result redirect into a validated public URL."""

    href = (href or "").strip()
    if not href:
        return None
    if href.startswith("//"):
        href = f"https:{href}"
    elif href.startswith("/"):
        href = urlunsplit(("https", "lite.duckduckgo.com", href, "", ""))

    try:
        parsed = urlsplit(href)
        target = parse_qs(parsed.query).get("uddg", [None])[0] or href
        return normalize_request_url(target)
    except (ValueError, UnsafeURLError):
        return None


def _is_relevant(text: str) -> bool:
    lowered = text.lower()
    return any(term in lowered for term in _RELEVANT_TERMS)


def parse_search_results(html: str) -> List[Tuple[str, str, str]]:
    """Return ``(href, title, snippet)`` tuples from a results page."""

    parser = _SearchResultParser()
    try:
        parser.feed(html or "")
        parser.close()
    except Exception as exc:  # pragma: no cover - defensive against odd markup
        logger.warning("Could not parse market search results: %s", exc)
    return parser.results


def search_market_snippets(
    *,
    startup_name: str,
    industry: str = "",
    website: str = "",
    max_results: int = 8,
    timeout_seconds: float = 8.0,
) -> List[MarketSnippet]:
    """Fetch public market snippets without using a database session.

    This function is safe to run in a worker thread. Database writes happen in
    :func:`store_market_snippets` on the request's session.
    """

    queries = build_queries(
        startup_name=startup_name,
        industry=industry,
        website=website,
    )
    if not queries:
        return []

    retriever = PublicDataRetriever(
        cache=None,
        timeout_seconds=timeout_seconds,
        max_pages=1,
        user_agent=SEARCH_USER_AGENT,
    )

    snippets: List[MarketSnippet] = []
    seen = set()
    # Take a few results from each query so one broad query cannot crowd out
    # the targeted differentiation and positioning research.
    per_query = max(3, (max(1, max_results) + len(queries) - 1) // len(queries))

    for query in queries:
        url = f"{SEARCH_ENDPOINT}?{urlencode({'q': query})}"
        source, failure = retriever.fetch_url(url)
        if source is None:
            logger.warning(
                "Market evidence search failed for %r: %s",
                query,
                failure.reason if failure else "no source returned",
            )
            continue

        taken = 0
        for href, title, snippet in parse_search_results(source.content):
            target = _resolve_result_url(href)
            if not target or target in seen:
                continue
            if not _is_relevant(f"{title} {snippet}"):
                continue

            seen.add(target)
            snippets.append(
                MarketSnippet(url=target, title=title, snippet=snippet)
            )
            taken += 1
            if taken >= per_query or len(snippets) >= max(1, max_results):
                break

        if len(snippets) >= max(1, max_results):
            return snippets

    return snippets


def store_market_snippets(
    db: Session,
    analysis: Analysis,
    startup: Startup,
    snippets: Sequence[MarketSnippet],
) -> int:
    """Persist new market snippets as unverified marketing evidence."""

    if not snippets:
        return 0

    existing = {
        row[0]
        for row in db.query(Evidence.source_url).filter(
            Evidence.analysis_id == analysis.id
        )
    }

    stored = 0
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    for item in snippets:
        if item.url in existing:
            continue

        text = f"{item.title}. {item.snippet}"
        content_hash = hashlib.sha256(
            text.encode("utf-8", errors="replace")
        ).hexdigest()

        db.add(
            Evidence(
                user_id=analysis.user_id,
                startup_id=startup.id,
                analysis_id=analysis.id,
                source_url=item.url,
                source_title=item.title,
                source_category="marketing",
                extracted_information=(
                    f"Title: {item.title}\nSnippet: {item.snippet}"
                ),
                raw_text=item.snippet,
                retrieval_date=now,
                verification_status="unverified",
                related_agent="market_analysis_agent",
                findings=[],
                source_metadata={
                    "market_research": True,
                    "source": "public_search_snippet",
                },
                content_hash=content_hash,
            )
        )
        existing.add(item.url)
        stored += 1

    if stored:
        db.commit()

    return stored

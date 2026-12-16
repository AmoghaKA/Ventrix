import http.client
import ipaddress
import re
import socket
import ssl
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Callable, List, Optional, Sequence
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

from app.data.cache import Cache


class UnsafeURLError(ValueError):
    """Raised when a URL is malformed or points at a non-public host."""


@dataclass(frozen=True)
class FetchedPage:
    status_code: int
    final_url: str
    content_type: str = ""
    content: str = ""
    redirect_location: Optional[str] = None


@dataclass(frozen=True)
class RetrievedSource:
    url: str
    final_url: str
    status_code: int
    content_type: str
    content: str
    from_cache: bool = False
    link_text: str = ""
    parent_url: Optional[str] = None


@dataclass(frozen=True)
class RetrievalFailure:
    url: str
    reason: str


@dataclass
class RetrievalReport:
    sources: List[RetrievedSource] = field(default_factory=list)
    failures: List[RetrievalFailure] = field(default_factory=list)


Fetcher = Callable[[str], FetchedPage]

_SKIPPED_EXTENSIONS = (
    ".7z",
    ".avi",
    ".css",
    ".doc",
    ".docx",
    ".gif",
    ".gz",
    ".ico",
    ".jpeg",
    ".jpg",
    ".js",
    ".json",
    ".mov",
    ".mp3",
    ".mp4",
    ".png",
    ".ppt",
    ".pptx",
    ".rar",
    ".svg",
    ".tar",
    ".webm",
    ".webp",
    ".woff",
    ".woff2",
    ".xls",
    ".xlsx",
    ".xml",
    ".zip",
)

_LINK_SCORES = {
    "annual report": 120,
    "annual-report": 120,
    "annualreport": 120,
    "document": 3,
    "report": 10,
    "10-k": 120,
    "10k": 120,
    "form 10-k": 120,
    "financial statements": 110,
    "consolidated statements": 105,
    "income statement": 100,
    "balance sheet": 100,
    "cash flow": 100,
    "cash-flow": 100,
    "download center": 95,
    "download-center": 95,
    "download": 55,
    "liquidity": 50,
    "capital expenditure": 50,
    "revenue": 40,
    "debt": 35,
    "about": 12,
    "company": 10,
    "team": 10,
    "founder": 9,
    "product": 8,
    "solution": 8,
    "pricing": 9,
    "customer": 9,
    "case": 8,
    "investor": 9,
    "funding": 9,
    "financial": 9,
    "press": 7,
    "news": 7,
    "media": 6,
    "blog": 5,
    "legal": 7,
    "terms": 7,
    "privacy": 7,
    "compliance": 7,
    "contact": 3,
    "career": 2,
}

_DOCUMENT_URL_RE = re.compile(
    r"(?:https?:)?//[^\s\"'<>]+|(?:/[^\s\"'<>]+)", re.IGNORECASE
)
_FINANCIAL_LINK_TERMS = tuple(
    term for term in _LINK_SCORES if term not in {"about", "company", "team", "founder", "product", "solution", "pricing", "customer", "case", "investor", "funding", "press", "news", "media", "blog", "legal", "terms", "privacy", "compliance", "contact", "career"}
)
_MULTI_LABEL_PUBLIC_SUFFIXES = {"co.uk", "com.au", "co.jp", "co.in", "com.br", "com.cn", "com.sg", "co.nz"}

_NEGATIVE_LINK_TERMS = (
    "login",
    "signin",
    "sign-in",
    "signup",
    "sign-up",
    "cart",
    "checkout",
    "wp-admin",
    "share=",
)


class _AnchorParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: List[tuple[str, str]] = []
        self._active_link: Optional[dict[str, str]] = None
        self._active_heading: Optional[str] = None
        self._heading_parts: List[str] = []
        self._script_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        attributes = {name.lower(): (value or "").strip() for name, value in attrs}
        if tag in {"h1", "h2", "h3"}:
            self._active_heading = tag
            self._heading_parts = []
        if tag == "script":
            self._script_depth += 1
        url = attributes.get("href") or attributes.get("data-href") or attributes.get("data-url") or attributes.get("data-download-url")
        if tag in {"a", "button", "link"} and url:
            text = attributes.get("aria-label") or attributes.get("title") or ""
            if tag == "link":
                text = f"{text} {attributes.get('rel', '')} canonical metadata"
                self.links.append((url, text))
            else:
                self._active_link = {"url": url, "text": text}
        elif attributes.get("data-href") or attributes.get("data-url"):
            self._active_link = {"url": attributes.get("data-href") or attributes.get("data-url", ""), "text": attributes.get("aria-label", "")}
        for attr in ("content", "data-url", "data-document-url", "data-download-url"):
            value = attributes.get(attr, "")
            if value and ("url" in attr or tag == "meta"):
                for candidate in _DOCUMENT_URL_RE.findall(value):
                    self.links.append((candidate, f"embedded metadata {attributes.get('name', '')} {attributes.get('property', '')}"))

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "script":
            self._script_depth = max(0, self._script_depth - 1)
        if tag in {"h1", "h2", "h3"} and self._active_heading == tag:
            self._active_heading = None
        if tag in {"a", "button", "link"} and self._active_link:
            heading = " ".join(self._heading_parts).strip()
            text = f"{heading} {self._active_link['text']}".strip()
            self.links.append((self._active_link["url"], text))
            self._active_link = None

    def handle_data(self, data: str) -> None:
        if self._script_depth:
            static_text = data.replace("\\/", "/").replace("&amp;", "&")
            for candidate in _DOCUMENT_URL_RE.findall(static_text):
                if _is_document_link(candidate):
                    self.links.append((candidate, "static financial document metadata"))
            return
        text = data.strip()
        if not text:
            return
        if self._active_heading:
            self._heading_parts.append(text)
        if self._active_link is not None:
            self._active_link["text"] = f"{self._active_link['text']} {text}".strip()


def normalize_request_url(website: str) -> str:
    value = (website or "").strip()
    if not value:
        raise UnsafeURLError("A website URL is required")
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        raise UnsafeURLError("Control characters are not allowed in website URLs")

    if "://" not in value:
        value = f"https://{value}"

    parsed = urlsplit(value)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise UnsafeURLError("Only http and https URLs are supported")
    if not parsed.hostname:
        raise UnsafeURLError("The website URL is missing a hostname")
    if parsed.username or parsed.password:
        raise UnsafeURLError("URLs containing credentials are not supported")
    try:
        port = parsed.port
    except ValueError as exc:
        raise UnsafeURLError("The website URL contains an invalid port") from exc
    if port == 0:
        raise UnsafeURLError("Port 0 is not a valid website port")
    expected_port = 443 if scheme == "https" else 80
    if port is not None and port != expected_port:
        raise UnsafeURLError("Only standard public web ports are supported")

    _validate_public_host(parsed.hostname)

    netloc = parsed.netloc.lower()
    path = parsed.path or "/"
    return urlunsplit((scheme, netloc, path, parsed.query, ""))


def _validate_public_host(hostname: str, *, resolve_dns: bool = False) -> None:
    host = hostname.rstrip(".").lower()

    if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
        raise UnsafeURLError("Local hosts cannot be retrieved")
    if host.endswith(".local") or host.endswith(".internal"):
        raise UnsafeURLError("Internal hosts cannot be retrieved")

    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not resolve_dns:
            return
        _resolve_public_host(host, None)
        return

    if not address.is_global:
        raise UnsafeURLError("Private or non-public IP addresses cannot be retrieved")


def _resolve_public_host(hostname: str, port: Optional[int]):
    """Resolve once, reject mixed/private answers, and return pinned addresses."""
    try:
        results = socket.getaddrinfo(
            hostname,
            port,
            type=socket.SOCK_STREAM,
        )
        addresses = [ipaddress.ip_address(result[4][0]) for result in results]
    except (OSError, ValueError, IndexError) as exc:
        raise UnsafeURLError("The website hostname could not be resolved") from exc
    if not results:
        raise UnsafeURLError("The website hostname could not be resolved")
    # Reject the host when any answer is non-public; a public answer cannot
    # mask a private address returned in the same DNS response.
    if any(not address.is_global for address in addresses):
        raise UnsafeURLError("Private or non-public IP addresses cannot be retrieved")
    return results


class PublicDataRetriever:
    """Retrieve public pages while enforcing a conservative robots policy.

    A valid robots.txt is evaluated with Python's RFC-style parser. A 404 means
    no policy was published and permits crawling. Every other robots retrieval
    or parsing failure blocks crawling for that origin. Redirects and DNS are
    handled by the same pinned public-HTTP path used for pages.
    """

    def __init__(
        self,
        cache: Optional[Cache] = None,
        fetcher: Optional[Fetcher] = None,
        *,
        timeout_seconds: float = 12.0,
        max_pages: int = 5,
        max_bytes: int = 12_000_000,
        max_total_bytes: int = 24_000_000,
        max_pdf_documents: int = 3,
        max_discovery_depth: int = 2,
        user_agent: str = "VentrixResearchBot/0.1 (+public due-diligence research)",
        max_redirects: int = 5,
    ) -> None:
        self.cache = cache
        self.fetcher = fetcher
        self.timeout_seconds = timeout_seconds
        self.max_pages = max(1, max_pages)
        self.max_bytes = max_bytes
        self.max_total_bytes = max(1, max_total_bytes)
        self.max_pdf_documents = max(0, max_pdf_documents)
        self.max_discovery_depth = max(0, max_discovery_depth)
        self.user_agent = user_agent
        self.max_redirects = max(0, max_redirects)

    def retrieve(
        self,
        website: str,
        *,
        max_pages: Optional[int] = None,
        additional_urls: Sequence[str] = (),
    ) -> RetrievalReport:
        root_url = normalize_request_url(website)
        page_limit = max(1, min(max_pages or self.max_pages, self.max_pages))
        report = RetrievalReport()
        origin_policies: dict[tuple[str, str, int], Optional[RobotFileParser]] = {}
        queue: list[tuple[int, int, str, str, Optional[str]]] = [(0, 10_000, root_url, "", None)]
        for index, extra in enumerate(additional_urls):
            try:
                candidate = normalize_request_url(extra)
            except UnsafeURLError as exc:
                report.failures.append(RetrievalFailure(str(extra), f"Unsafe document URL: {exc}"))
                continue
            queue.append((0, 9_000 - index, candidate, "official financial document", root_url))

        attempted: set[str] = set()
        total_bytes = 0
        pdf_count = 0
        last_request_at = time.monotonic()
        while queue and len(report.sources) + len(report.failures) < page_limit:
            queue.sort(key=lambda item: (item[0], -item[1]))
            depth, _, candidate, link_text, parent_url = queue.pop(0)
            if candidate in attempted:
                continue
            attempted.add(candidate)
            origin = _origin_tuple(candidate)
            if origin not in origin_policies:
                robots, robots_failure = self._load_robots(candidate)
                if robots_failure:
                    report.failures.append(robots_failure)
                    origin_policies[origin] = None
                    continue
                origin_policies[origin] = robots
            robots = origin_policies[origin]
            if robots is not None and not robots.can_fetch(self.user_agent, candidate):
                report.failures.append(RetrievalFailure(candidate, "Blocked by the site's robots.txt policy"))
                continue
            remaining = self.max_total_bytes - total_bytes
            if remaining <= 0:
                report.failures.append(RetrievalFailure(candidate, "Total retrieval byte limit reached"))
                break
            self._wait_for_robots_rate(robots, last_request_at)
            source, failure = self._fetch(candidate, response_limit=min(self.max_bytes, remaining))
            last_request_at = time.monotonic()
            if failure:
                report.failures.append(failure)
                continue
            if source is None:
                continue
            source = RetrievedSource(
                url=source.url,
                final_url=source.final_url,
                status_code=source.status_code,
                content_type=source.content_type,
                content=source.content,
                from_cache=source.from_cache,
                link_text=link_text,
                parent_url=parent_url,
            )
            size = _content_size(source)
            total_bytes += size
            is_pdf = _page_contains_pdf(FetchedPage(source.status_code, source.final_url, source.content_type, source.content))
            if is_pdf:
                pdf_count += 1
                if pdf_count > self.max_pdf_documents:
                    report.failures.append(RetrievalFailure(candidate, "PDF document limit exceeded"))
                    continue
            report.sources.append(source)

            if depth >= self.max_discovery_depth or not _is_html(source.content_type):
                continue
            for score, link, text in self._ranked_links(source.content, source.final_url):
                if link in attempted or any(item[2] == link for item in queue):
                    continue
                if score <= 0:
                    continue
                target_host = urlsplit(link).hostname or ""
                source_host = urlsplit(source.final_url).hostname or ""
                if not _same_site_or_sec(source_host, target_host, text, link):
                    continue
                queue.append((depth + 1, score, link, text, source.final_url))

        return report

    def fetch_url(
        self,
        url: str,
    ) -> tuple[Optional[RetrievedSource], Optional[RetrievalFailure]]:
        """Fetch one absolute URL under the same safety and robots policy.

        ``retrieve`` is designed to crawl links on one website. Research
        sources such as a search-results page need a single-page fetch, so
        this exposes the guarded fetch path without following links.
        """
        try:
            candidate = normalize_request_url(url)
        except UnsafeURLError as exc:
            return None, RetrievalFailure(url, str(exc))

        robots, robots_failure = self._load_robots(candidate)
        if robots_failure:
            return None, robots_failure
        if robots is not None and not robots.can_fetch(self.user_agent, candidate):
            return None, RetrievalFailure(
                candidate,
                "Blocked by the site's robots.txt policy",
            )
        return self._fetch(candidate)

    def _wait_for_robots_rate(
        self,
        robots: Optional[RobotFileParser],
        last_request_at: float,
    ) -> None:
        if robots is None:
            return
        delays = []
        crawl_delay = robots.crawl_delay(self.user_agent)
        if crawl_delay is not None:
            delays.append(float(crawl_delay))
        request_rate = robots.request_rate(self.user_agent)
        if request_rate and request_rate.requests > 0:
            delays.append(float(request_rate.seconds) / request_rate.requests)
        delay = max(delays, default=0.0)
        remaining = delay - (time.monotonic() - last_request_at)
        if remaining > 0:
            time.sleep(remaining)

    def _load_robots(
        self,
        website_url: str,
    ) -> tuple[Optional[RobotFileParser], Optional[RetrievalFailure]]:
        parsed = urlsplit(website_url)
        robots_url = urlunsplit((parsed.scheme, parsed.netloc, "/robots.txt", "", ""))
        source, failure = self._fetch(robots_url)

        # RFC 9309 treats a 4xx response as unavailable. Ventrix adopts the
        # narrower 404 exception; authorization, rate-limit, server, network,
        # redirect, and parsing failures all fail closed.
        if failure:
            if failure.reason == "HTTP 404":
                parser = RobotFileParser(robots_url)
                parser.parse([])
                return parser, None
            return None, RetrievalFailure(
                robots_url,
                f"Crawling blocked because robots.txt could not be retrieved: {failure.reason}",
            )
        if source is None or source.status_code != 200:
            return None, RetrievalFailure(
                robots_url,
                "Crawling blocked because robots.txt returned an unusable response",
            )

        parser = RobotFileParser(robots_url)
        try:
            parser.parse(source.content.splitlines())
        except Exception:
            return None, RetrievalFailure(
                robots_url,
                "Crawling blocked because robots.txt could not be parsed",
            )
        return parser, None

    def _fetch(self, url: str, *, response_limit: Optional[int] = None):
        byte_limit = min(self.max_bytes, response_limit or self.max_bytes)
        if self.cache:
            cached = self.cache.get(url)
            if cached:
                if cached.error:
                    return None, RetrievalFailure(url, cached.error)
                if cached.status_code is not None and cached.status_code >= 400:
                    return None, RetrievalFailure(
                        url,
                        f"HTTP {cached.status_code}",
                    )
                cached_source = RetrievedSource(
                        url=url,
                        final_url=cached.final_url or url,
                        status_code=cached.status_code or 200,
                        content_type=cached.content_type or "",
                        content=cached.content or "",
                        from_cache=True,
                    )
                if _content_size(cached_source) > byte_limit:
                    return None, RetrievalFailure(url, "Cached response exceeds the current response size limit")
                return cached_source, None

        try:
            page = self._fetch_page(url, byte_limit=byte_limit)
        except Exception as exc:
            reason = f"Fetch failed: {exc}"
            if self.cache:
                self.cache.set(url, error=reason)
            return None, RetrievalFailure(url, reason)

        try:
            final_url = normalize_request_url(page.final_url or url)
        except UnsafeURLError as exc:
            reason = f"Unsafe redirect: {exc}"
            if self.cache:
                self.cache.set(url, error=reason)
            return None, RetrievalFailure(url, reason)

        if page.status_code >= 400:
            reason = f"HTTP {page.status_code}"
            if self.cache:
                self.cache.set(
                    url,
                    final_url=final_url,
                    status_code=page.status_code,
                    error=reason,
                )
            return None, RetrievalFailure(url, reason)

        if page.status_code < 200 or page.status_code >= 300:
            reason = f"Unexpected HTTP status {page.status_code}"
            if self.cache:
                self.cache.set(
                    url,
                    final_url=final_url,
                    status_code=page.status_code,
                    error=reason,
                )
            return None, RetrievalFailure(url, reason)

        content_type = (page.content_type or "").split(";", 1)[0].strip().lower()
        allowed_types = {"text/html", "application/xhtml+xml", "text/plain"}
        pdf_content = _page_contains_pdf(page)
        if content_type == "application/pdf" or (
            content_type == "application/octet-stream" and pdf_content
        ):
            pass
        elif content_type and content_type not in allowed_types:
            reason = f"Unsupported content type: {content_type}"
            if self.cache:
                self.cache.set(
                    url,
                    final_url=final_url,
                    status_code=page.status_code,
                    content_type=content_type,
                    error=reason,
                )
            return None, RetrievalFailure(url, reason)

        content_size = len(page.content.encode("utf-8", errors="replace"))
        if pdf_content:
            content_size = len(page.content.encode("latin-1", errors="replace"))
        if content_size > byte_limit:
            reason = "Response exceeded the maximum allowed size"
            if self.cache:
                self.cache.set(
                    url,
                    final_url=final_url,
                    status_code=page.status_code,
                    content_type=content_type,
                    error=reason,
                )
            return None, RetrievalFailure(url, reason)

        if self.cache:
            self.cache.set(
                url,
                final_url=final_url,
                status_code=page.status_code,
                content_type=content_type,
                content=page.content,
            )

        return (
            RetrievedSource(
                url=url,
                final_url=final_url,
                status_code=page.status_code,
                content_type=content_type,
                content=page.content,
            ),
            None,
        )

    def _fetch_page(self, url: str, *, byte_limit: Optional[int] = None) -> FetchedPage:
        if self.fetcher is not None:
            return self.fetcher(url)

        current_url = normalize_request_url(url)
        for redirect_count in range(self.max_redirects + 1):
            page = self._request_pinned(current_url, byte_limit=byte_limit)
            if not page.redirect_location:
                return page
            if redirect_count >= self.max_redirects:
                raise ValueError("The page exceeded the redirect limit")
            # The next hop is normalized and DNS-pinned by _request_pinned
            # before a socket is opened for it.
            current_url = normalize_request_url(
                urljoin(current_url, page.redirect_location)
            )

        raise ValueError("The page exceeded the redirect limit")

    def _request_pinned(self, url: str, *, byte_limit: Optional[int] = None) -> FetchedPage:
        """Fetch one URL while connecting only to a validated DNS address.

        The socket connects to an IP from the validated DNS answer directly,
        while TLS SNI and the HTTP Host header retain the original hostname.
        This closes the DNS check/connect rebinding window.
        """
        parsed = urlsplit(normalize_request_url(url))
        hostname = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        results = _resolve_public_host(hostname, port)

        request_path = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
        if parsed.query:
            request_path += "?" + quote(parsed.query, safe="/?@!$&'()*+,;=:%-._~")
        host_header = f"[{hostname}]" if ":" in hostname else hostname
        if port != (443 if parsed.scheme == "https" else 80):
            host_header = f"{host_header}:{port}"

        last_error: Optional[OSError] = None
        for family, socktype, protocol, _, sockaddr in results:
            raw_socket = socket.socket(family, socktype, protocol)
            raw_socket.settimeout(self.timeout_seconds)
            connection = raw_socket
            try:
                raw_socket.connect(sockaddr)
                if parsed.scheme == "https":
                    connection = ssl.create_default_context().wrap_socket(
                        raw_socket,
                        server_hostname=hostname,
                    )
                request = (
                    f"GET {request_path} HTTP/1.1\r\n"
                    f"Host: {host_header}\r\n"
                    f"User-Agent: {self.user_agent}\r\n"
                    "Accept: text/html,application/xhtml+xml,text/plain;q=0.8\r\n"
                    "Accept-Encoding: identity\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii", errors="strict")
                connection.sendall(request)
                response = http.client.HTTPResponse(connection)
                response.begin()
                content_type = response.headers.get("content-type", "")
                if response.status in {301, 302, 303, 307, 308}:
                    return FetchedPage(
                        status_code=response.status,
                        final_url=url,
                        content_type=content_type,
                        redirect_location=response.headers.get("location"),
                    )

                response_max = min(self.max_bytes, byte_limit or self.max_bytes)
                body = response.read(response_max + 1)
                if len(body) > response_max:
                    raise ValueError("Response exceeded the maximum allowed size")
                charset = response.headers.get_content_charset() or "utf-8"
                is_pdf = (
                    content_type.split(";", 1)[0].strip().lower() == "application/pdf"
                    or b"%PDF-" in body[:1024]
                )
                return FetchedPage(
                    status_code=response.status,
                    final_url=url,
                    content_type=content_type,
                    content=body.decode(
                        "latin-1" if is_pdf else charset,
                        errors="replace",
                    ),
                )
            except OSError as exc:
                last_error = exc
            finally:
                connection.close()
                if connection is not raw_socket:
                    raw_socket.close()

        raise OSError(f"Could not connect to the public website: {last_error}")


    def _ranked_links(self, html: str, base_url: str) -> Sequence[tuple[int, str, str]]:
        parser = _AnchorParser()
        try:
            parser.feed(html)
        except Exception:
            return []

        base_host = urlsplit(base_url).hostname
        if not base_host:
            return []
        seen = {normalize_request_url(base_url)}
        scored: List[tuple[int, int, str, str]] = []

        for index, (href, link_text) in enumerate(parser.links):
            href = href.strip()
            if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
                continue

            absolute = urljoin(base_url, href)
            parsed = urlsplit(absolute)
            if parsed.scheme.lower() not in {"http", "https"}:
                continue
            path = parsed.path.lower()
            if path.endswith(_SKIPPED_EXTENSIONS):
                continue

            try:
                candidate = normalize_request_url(absolute)
            except UnsafeURLError:
                continue

            if candidate in seen:
                continue
            seen.add(candidate)

            hint = f"{link_text} {parsed.path}?{parsed.query}".lower()
            if any(term in hint for term in _NEGATIVE_LINK_TERMS):
                continue

            score = sum(points for term, points in _LINK_SCORES.items() if term in hint)
            if _is_document_link(hint):
                score += 80
            scored.append((score, index, candidate, link_text))

        scored.sort(key=lambda item: (-item[0], item[1]))
        return [(score, candidate, text) for score, _, candidate, text in scored]

    def _discover_links(self, html: str, base_url: str) -> Sequence[str]:
        """Compatibility API returning candidates in financial relevance order."""
        return [candidate for _, candidate, _ in self._ranked_links(html, base_url)]


def _is_html(content_type: str) -> bool:
    return (content_type or "").split(";", 1)[0].strip().lower() in {"text/html", "application/xhtml+xml"}


def _content_size(source: RetrievedSource) -> int:
    try:
        return len(source.content.encode("latin-1")) if _page_contains_pdf(
            FetchedPage(source.status_code, source.final_url, source.content_type, source.content)
        ) else len(source.content.encode("utf-8", errors="replace"))
    except UnicodeEncodeError:
        return len(source.content.encode("utf-8", errors="replace"))


def _is_document_link(hint: str) -> bool:
    lowered = hint.lower()
    return any(term in lowered for term in _FINANCIAL_LINK_TERMS) or lowered.rstrip().endswith((".pdf", ".htm", ".html"))


def _same_site_or_sec(source_host: str, target_host: str, link_text: str, url: str) -> bool:
    source = (source_host or "").lower().rstrip(".")
    target = (target_host or "").lower().rstrip(".")
    if source == target or source.endswith("." + target) or target.endswith("." + source):
        return True
    if _registrable_domain(source) == _registrable_domain(target):
        return True
    hint = f"{link_text} {url}".lower()
    if (target == "sec.gov" or target.endswith(".sec.gov")) and _is_document_link(hint):
        return True
    is_microsoft_host = source == "microsoft.com" or source.endswith(".microsoft.com")
    return target == "aka.ms" and is_microsoft_host and _is_document_link(hint)


def _registrable_domain(hostname: str) -> str:
    labels = (hostname or "").lower().rstrip(".").split(".")
    if len(labels) <= 2:
        return ".".join(labels)
    suffix = ".".join(labels[-2:])
    return ".".join(labels[-3:]) if suffix in _MULTI_LABEL_PUBLIC_SUFFIXES else suffix


def _origin_tuple(url: str) -> tuple[str, str, int]:
    parsed = urlsplit(url)
    default_port = 443 if parsed.scheme.lower() == "https" else 80
    return parsed.scheme.lower(), (parsed.hostname or "").lower(), parsed.port or default_port


def _page_contains_pdf(page: FetchedPage) -> bool:
    if (page.content_type or "").split(";", 1)[0].strip().lower() == "application/pdf":
        return True
    try:
        return b"%PDF-" in page.content.encode("latin-1")[:1024]
    except UnicodeEncodeError:
        return False

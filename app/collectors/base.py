"""Shared collector models, SSRF-safe HTTP client, robots.txt check, and HTML parser."""

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from app.security.url_guard import Resolver, URLValidationError, async_validate_url

USER_AGENT = "CompanyIntelligenceAgent/0.1 (+https://github.com/Dhruv20102003/Intelligent_agent)"
MAX_SIGNAL_CHARS = 4000
MAX_RESPONSE_BYTES = 1_000_000
DEFAULT_TIMEOUT_SECONDS = 15.0
MAX_REDIRECTS = 5

_WHITESPACE_RE = re.compile(r"\s+")
_SKIP_TAGS: frozenset[str] = frozenset({"script", "style", "noscript", "svg", "template", "head"})

_MAX_CHALLENGE_PAGE_CHARS = 600
_BLOCKED_TEXT_MARKERS: tuple[str, ...] = (
    "verify you are human",
    "checking your browser",
    "attention required! | cloudflare",
    "cf-turnstile",
    "g-recaptcha",
    "h-captcha",
    "enable javascript and cookies to continue",
    "access denied",
    "please sign in to continue",
)


@dataclass(frozen=True, slots=True)
class CollectedSignal:
    """Normalized signal output returned by every collector."""

    source: str
    url: str | None
    content: str
    ok: bool
    error: str | None = None


@dataclass(frozen=True, slots=True)
class SafeHTTPResponse:
    """Size-capped HTTP response returned after SSRF-validated redirect hops."""

    final_url: str
    status_code: int
    content_type: str
    text: str


class SafeHTTPError(RuntimeError):
    """Raised when an outbound HTTP request exceeds limits or fails safety checks."""


class _TextAndLinksParser(HTMLParser):
    """Minimal stdlib HTML parser extracting visible text, title, and anchor links."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self._in_anchor = False
        self._current_href: str | None = None
        self._current_anchor_parts: list[str] = []
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []
        self.links: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        if tag_lower == "title":
            self._in_title = True
            return
        if tag_lower in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth == 0 and tag_lower == "a":
            href = dict(attrs).get("href")
            if href:
                self._in_anchor = True
                self._current_href = href.strip()
                self._current_anchor_parts = []

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if tag_lower == "title":
            self._in_title = False
            return
        if tag_lower in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if tag_lower == "a" and self._in_anchor:
            label = normalize_whitespace(" ".join(self._current_anchor_parts))
            if self._current_href:
                self.links.append((self._current_href, label))
            self._in_anchor = False
            self._current_href = None
            self._current_anchor_parts = []

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._skip_depth > 0:
            return
        if data.strip():
            self.text_parts.append(data)
            if self._in_anchor:
                self._current_anchor_parts.append(data)


def normalize_whitespace(text: str) -> str:
    """Collapse repeated whitespace into single spaces and trim edges."""
    return _WHITESPACE_RE.sub(" ", text).strip()


def cap_text(text: str, limit: int = MAX_SIGNAL_CHARS) -> str:
    """Trim extracted text to fit free-tier LLM budgets."""
    cleaned = normalize_whitespace(text)
    if len(cleaned) <= limit:
        return cleaned
    suffix = " ... [truncated]"
    return cleaned[: max(0, limit - len(suffix))].rstrip() + suffix


def extract_text_and_links(html: str) -> tuple[str, str, list[tuple[str, str]]]:
    """Return (title, visible_text, [(href, label), ...]) from raw HTML."""
    parser = _TextAndLinksParser()
    parser.feed(html)
    parser.close()
    title = normalize_whitespace(" ".join(parser.title_parts))
    text = normalize_whitespace(" ".join(parser.text_parts))
    return title, text, parser.links


def detect_blocked_page(status_code: int | None, text: str) -> str | None:
    """Return a short reason if a response looks blocked, gated, or CAPTCHA-protected."""
    if status_code in (401, 403, 429, 451):
        return f"blocked: http_{status_code}"

    # Apply text markers only to very short pages so normal content mentioning
    # phrases like "access denied" or embedding a CAPTCHA widget is not rejected.
    stripped = text.strip()
    if len(stripped) > _MAX_CHALLENGE_PAGE_CHARS:
        return None

    sample = stripped.lower()
    for marker in _BLOCKED_TEXT_MARKERS:
        if marker in sample:
            return f"blocked: challenge_marker ({marker})"
    return None


async def safe_http_get(
    client: httpx.AsyncClient,
    url: str,
    *,
    resolver: Resolver | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_redirects: int = MAX_REDIRECTS,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> SafeHTTPResponse:
    """Perform an HTTP GET enforcing URL validation on every redirect and capping bytes."""
    current_url = await async_validate_url(url, resolver=resolver)
    headers = {"User-Agent": USER_AGENT}

    for _hop in range(max_redirects + 1):
        async with client.stream(
            "GET",
            current_url,
            headers=headers,
            follow_redirects=False,
            timeout=timeout,
        ) as response:
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    raise SafeHTTPError(f"Redirect without Location header from {current_url}")
                next_url = urljoin(current_url, location.strip())
                current_url = await async_validate_url(next_url, resolver=resolver)
                continue

            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise SafeHTTPError(f"Response exceeded {max_bytes} byte limit: {current_url}")
                chunks.append(chunk)

            raw_bytes = b"".join(chunks)
            encoding = response.encoding or "utf-8"
            body = raw_bytes.decode(encoding, errors="replace")
            return SafeHTTPResponse(
                final_url=current_url,
                status_code=response.status_code,
                content_type=response.headers.get("content-type", ""),
                text=body,
            )

    raise SafeHTTPError(f"Too many redirects (>{max_redirects}) for {url}")


async def check_robots_allowed(
    client: httpx.AsyncClient,
    target_url: str,
    *,
    resolver: Resolver | None = None,
    timeout: float = 8.0,
) -> tuple[bool, str | None]:
    """Check robots.txt for target_url using the SSRF-guarded HTTP client.

    Returns (allowed, reason_if_disallowed). Unreachable or 404 robots.txt defaults to allowed,
    matching RFC 9309 conventions.
    """
    try:
        validated = await async_validate_url(target_url, resolver=resolver)
    except URLValidationError as exc:
        return False, f"blocked: {exc}"

    parts = urlsplit(validated)
    robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"

    try:
        resp = await safe_http_get(
            client,
            robots_url,
            resolver=resolver,
            timeout=timeout,
            max_bytes=200_000,
        )
    except (URLValidationError, SafeHTTPError, httpx.HTTPError):
        return True, None

    if resp.status_code >= 400:
        return True, None

    parser = RobotFileParser()
    parser.parse(resp.text.splitlines())
    if parser.can_fetch(USER_AGENT, validated):
        return True, None
    return False, "blocked: disallowed by robots.txt"

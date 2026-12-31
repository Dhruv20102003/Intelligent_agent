"""Playwright-based careers collector looking for open roles and manual/ops signals."""

from urllib.parse import urljoin, urlsplit

import httpx
from playwright.async_api import Browser
from playwright.async_api import Error as PlaywrightError

from app.collectors.base import (
    DEFAULT_TIMEOUT_SECONDS,
    MAX_SIGNAL_CHARS,
    CollectedSignal,
    cap_text,
    check_robots_allowed,
    detect_blocked_page,
    extract_text_and_links,
)
from app.collectors.website import PageFetcher, PageSnapshot, fetch_page_with_playwright
from app.security.url_guard import (
    Resolver,
    URLValidationError,
    async_validate_url,
    normalize_candidate_url,
)

_CAREER_KEYWORDS: tuple[str, ...] = ("/careers", "/career", "/jobs", "/join", "/open-roles")
_OPS_KEYWORDS: tuple[str, ...] = (
    "operations",
    "data entry",
    "manual",
    "coordinator",
    "analyst",
    "billing",
    "invoice",
    "support",
    "compliance",
    "onboarding",
    "spreadsheet",
    "back-office",
    "procurement",
    "logistics",
)


def _find_careers_url(base_url: str, links: list[tuple[str, str]]) -> str | None:
    base_host = (urlsplit(base_url).hostname or "").lower()
    for href, label in links:
        candidate = urljoin(base_url, href)
        parts = urlsplit(candidate)
        if parts.scheme not in ("http", "https"):
            continue
        if (parts.hostname or "").lower() != base_host:
            continue
        path_lower = parts.path.lower()
        label_lower = label.lower()
        if any(k in path_lower for k in _CAREER_KEYWORDS) or any(
            k in label_lower for k in ("careers", "jobs", "we're hiring", "open roles")
        ):
            return candidate
    return None


def _summarize_ops_hits(text: str) -> str:
    lower = text.lower()
    matched = [kw for kw in _OPS_KEYWORDS if kw in lower]
    if not matched:
        return ""
    return (
        "[Weak keyword hint — not proof of hiring or manual work] "
        f"Keywords found: {', '.join(matched)}\n"
    )


async def collect_careers(
    website: str,
    *,
    http_client: httpx.AsyncClient,
    browser: Browser | None = None,
    page_fetcher: PageFetcher | None = None,
    resolver: Resolver | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_chars: int = MAX_SIGNAL_CHARS,
) -> CollectedSignal:
    """Discover and scrape a company's careers page one page at a time."""
    if not website or not website.strip():
        return CollectedSignal(
            source="careers",
            url=None,
            content="",
            ok=False,
            error="missing website",
        )

    try:
        home_url = await async_validate_url(normalize_candidate_url(website), resolver=resolver)
    except URLValidationError as exc:
        return CollectedSignal(
            source="careers",
            url=website.strip(),
            content="",
            ok=False,
            error=f"blocked: {exc}",
        )

    if page_fetcher is not None:
        fetch = page_fetcher
    elif browser is not None:

        async def _pw_fetch(url: str, ms: int) -> PageSnapshot:
            return await fetch_page_with_playwright(browser, url, ms, resolver=resolver)

        fetch = _pw_fetch
    else:
        return CollectedSignal(
            source="careers",
            url=home_url,
            content="",
            ok=False,
            error="browser unavailable",
        )

    timeout_ms = int(timeout_seconds * 1000)
    parts = urlsplit(home_url)
    origin = f"{parts.scheme}://{parts.netloc}"

    # Try discovering the careers link from homepage first, else fallback to /careers and /jobs.
    candidate_urls: list[str] = []
    home_allowed, _ = await check_robots_allowed(http_client, home_url, resolver=resolver)
    if home_allowed:
        try:
            home = await fetch(home_url, timeout_ms)
            _title, _text, links = extract_text_and_links(home.html)
            discovered = _find_careers_url(home.final_url, links)
            if discovered:
                candidate_urls.append(discovered)
        except (URLValidationError, PlaywrightError, TimeoutError, OSError):
            pass

    for fallback_path in ("/careers", "/jobs"):
        fallback = urljoin(origin, fallback_path)
        if fallback not in candidate_urls:
            candidate_urls.append(fallback)

    last_error = "no careers page found"
    for candidate in candidate_urls:
        try:
            validated = await async_validate_url(candidate, resolver=resolver)
        except URLValidationError as exc:
            last_error = f"blocked: {exc}"
            continue

        allowed, reason = await check_robots_allowed(http_client, validated, resolver=resolver)
        if not allowed:
            last_error = reason or "blocked: disallowed by robots.txt"
            continue

        try:
            snap = await fetch(validated, timeout_ms)
        except (URLValidationError, PlaywrightError, TimeoutError, OSError) as exc:
            last_error = f"fetch_error: {type(exc).__name__}: {exc}"
            continue

        if snap.status_code is not None and snap.status_code == 404:
            last_error = "careers page not found (404)"
            continue

        title, text, _ = extract_text_and_links(snap.html)
        block_reason = detect_blocked_page(snap.status_code, f"{title} {text}")
        if block_reason is not None:
            return CollectedSignal(
                source="careers",
                url=snap.final_url,
                content="",
                ok=False,
                error=block_reason,
            )

        if not text:
            continue

        ops_summary = _summarize_ops_hits(text)
        body = cap_text(
            f"[Careers: {snap.final_url}]\nTitle: {title}\n{ops_summary}{text}",
            max_chars,
        )
        return CollectedSignal(source="careers", url=snap.final_url, content=body, ok=True)

    return CollectedSignal(source="careers", url=home_url, content="", ok=False, error=last_error)

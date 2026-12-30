"""Playwright-based website collector (homepage + about page) with SSRF interception."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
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
from app.security.url_guard import (
    Resolver,
    URLValidationError,
    async_validate_url,
    build_playwright_route_handler,
    normalize_candidate_url,
)


@dataclass(frozen=True, slots=True)
class PageSnapshot:
    """Rendered page state returned by Playwright (or a test fake)."""

    final_url: str
    status_code: int | None
    title: str
    html: str


PageFetcher = Callable[[str, int], Awaitable[PageSnapshot]]


async def fetch_page_with_playwright(
    browser: Browser,
    url: str,
    timeout_ms: int,
    *,
    resolver: Resolver | None = None,
) -> PageSnapshot:
    """Open one isolated context + page, enforce SSRF + asset blocking, and close cleanly."""
    validator = partial(async_validate_url, resolver=resolver)
    route_handler = build_playwright_route_handler(validator=validator)
    context = await browser.new_context(java_script_enabled=True)
    page = await context.new_page()
    try:
        await page.route("**/*", route_handler)
        response = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        status_code = response.status if response is not None else None
        final_url = page.url
        await async_validate_url(final_url, resolver=resolver)
        title = await page.title()
        html = await page.content()
        return PageSnapshot(final_url=final_url, status_code=status_code, title=title, html=html)
    finally:
        await page.close()
        await context.close()


def _find_about_link(base_url: str, links: list[tuple[str, str]]) -> str | None:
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
        is_about = any(k in path_lower for k in ("/about", "/company", "/who-we-are")) or (
            "about" in label_lower and len(label_lower) <= 24
        )
        if is_about and candidate.rstrip("/") != base_url.rstrip("/"):
            return candidate
    return None


async def collect_website(
    website: str,
    *,
    http_client: httpx.AsyncClient,
    browser: Browser | None = None,
    page_fetcher: PageFetcher | None = None,
    resolver: Resolver | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_chars: int = MAX_SIGNAL_CHARS,
) -> CollectedSignal:
    """Collect homepage and optional about-page text while obeying robots.txt and SSRF rules."""
    if not website or not website.strip():
        return CollectedSignal(
            source="website",
            url=None,
            content="",
            ok=False,
            error="missing website",
        )

    try:
        start_url = await async_validate_url(normalize_candidate_url(website), resolver=resolver)
    except URLValidationError as exc:
        return CollectedSignal(
            source="website",
            url=website.strip(),
            content="",
            ok=False,
            error=f"blocked: {exc}",
        )

    allowed, reason = await check_robots_allowed(http_client, start_url, resolver=resolver)
    if not allowed:
        return CollectedSignal(
            source="website",
            url=start_url,
            content="",
            ok=False,
            error=reason or "blocked: robots.txt",
        )

    if page_fetcher is not None:
        fetch = page_fetcher
    elif browser is not None:

        async def _pw_fetch(url: str, ms: int) -> PageSnapshot:
            return await fetch_page_with_playwright(browser, url, ms, resolver=resolver)

        fetch = _pw_fetch
    else:
        return CollectedSignal(
            source="website",
            url=start_url,
            content="",
            ok=False,
            error="browser unavailable",
        )

    timeout_ms = int(timeout_seconds * 1000)
    try:
        home = await fetch(start_url, timeout_ms)
    except (URLValidationError, PlaywrightError, TimeoutError, OSError) as exc:
        return CollectedSignal(
            source="website",
            url=start_url,
            content="",
            ok=False,
            error=f"fetch_error: {type(exc).__name__}: {exc}",
        )

    home_title, home_text, home_links = extract_text_and_links(home.html)
    block_reason = detect_blocked_page(home.status_code, f"{home_title} {home_text}")
    if block_reason is not None:
        return CollectedSignal(
            source="website",
            url=home.final_url,
            content="",
            ok=False,
            error=block_reason,
        )

    sections: list[str] = [f"[Homepage: {home.final_url}]\nTitle: {home_title}\n{home_text}"]

    about_url = _find_about_link(home.final_url, home_links)
    if about_url is not None:
        try:
            validated_about = await async_validate_url(about_url, resolver=resolver)
            about_allowed, _ = await check_robots_allowed(
                http_client, validated_about, resolver=resolver
            )
            if about_allowed:
                about = await fetch(validated_about, timeout_ms)
                about_title, about_text, _ = extract_text_and_links(about.html)
                if detect_blocked_page(about.status_code, f"{about_title} {about_text}") is None:
                    sections.append(
                        f"[About: {about.final_url}]\nTitle: {about_title}\n{about_text}"
                    )
        except (URLValidationError, PlaywrightError, TimeoutError, OSError):
            # About page failure should never fail a valid homepage signal.
            pass

    combined = cap_text("\n\n".join(sections), limit=max_chars)
    return CollectedSignal(
        source="website",
        url=home.final_url,
        content=combined,
        ok=bool(combined),
        error=None if combined else "empty page content",
    )

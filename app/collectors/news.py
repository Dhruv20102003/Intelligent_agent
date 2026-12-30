"""Google News RSS signal collector parsed safely with defusedxml."""

from urllib.parse import urlencode
from xml.etree.ElementTree import ParseError

import httpx
from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException

from app.collectors.base import (
    DEFAULT_TIMEOUT_SECONDS,
    MAX_SIGNAL_CHARS,
    CollectedSignal,
    SafeHTTPError,
    cap_text,
    detect_blocked_page,
    safe_http_get,
)
from app.security.url_guard import Resolver, URLValidationError

GOOGLE_NEWS_RSS_URL = "https://news.google.com/rss/search"
MAX_NEWS_ITEMS = 10


async def collect_news(
    company_name: str,
    *,
    http_client: httpx.AsyncClient,
    resolver: Resolver | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_chars: int = MAX_SIGNAL_CHARS,
    max_items: int = MAX_NEWS_ITEMS,
) -> CollectedSignal:
    """Fetch recent Google News RSS items for the company name."""
    clean_name = company_name.strip()
    if not clean_name:
        return CollectedSignal(
            source="news",
            url=None,
            content="",
            ok=False,
            error="missing company_name",
        )

    params = urlencode(
        {
            "q": f'"{clean_name}"',
            "hl": "en-US",
            "gl": "US",
            "ceid": "US:en",
        }
    )
    rss_url = f"{GOOGLE_NEWS_RSS_URL}?{params}"

    try:
        resp = await safe_http_get(
            http_client,
            rss_url,
            resolver=resolver,
            timeout=timeout_seconds,
            max_bytes=500_000,
        )
    except (URLValidationError, SafeHTTPError, httpx.HTTPError) as exc:
        return CollectedSignal(
            source="news",
            url=rss_url,
            content="",
            ok=False,
            error=f"fetch_error: {type(exc).__name__}: {exc}",
        )

    block_reason = detect_blocked_page(resp.status_code, resp.text)
    if block_reason is not None:
        return CollectedSignal(source="news", url=rss_url, content="", ok=False, error=block_reason)

    if resp.status_code != 200:
        return CollectedSignal(
            source="news",
            url=rss_url,
            content="",
            ok=False,
            error=f"http_{resp.status_code}",
        )

    try:
        root = SafeET.fromstring(resp.text)
    except (DefusedXmlException, ParseError) as exc:
        return CollectedSignal(
            source="news",
            url=rss_url,
            content="",
            ok=False,
            error=f"xml_parse_error: {type(exc).__name__}",
        )

    lines: list[str] = []
    for item in root.findall("./channel/item")[:max_items]:
        title = (item.findtext("title") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        source_el = item.find("source")
        source_name = (source_el.text or "").strip() if source_el is not None else ""
        if not title:
            continue
        meta = " | ".join(part for part in (source_name, pub_date) if part)
        lines.append(f"- {title} ({meta})" if meta else f"- {title}")

    if not lines:
        return CollectedSignal(
            source="news",
            url=rss_url,
            content="No recent news items found.",
            ok=True,
        )

    return CollectedSignal(
        source="news",
        url=rss_url,
        content=cap_text("\n".join(lines), limit=max_chars),
        ok=True,
    )

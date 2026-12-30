"""Hacker News Algolia Search API collector for public tech discussion."""

import json
from urllib.parse import urlencode

import httpx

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

HN_ALGOLIA_SEARCH_URL = "https://hn.algolia.com/api/v1/search"
MAX_HN_ITEMS = 10


async def collect_hackernews(
    company_name: str,
    *,
    http_client: httpx.AsyncClient,
    resolver: Resolver | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_chars: int = MAX_SIGNAL_CHARS,
    max_items: int = MAX_HN_ITEMS,
) -> CollectedSignal:
    """Fetch public Hacker News story mentions from the Algolia Search API."""
    clean_name = company_name.strip()
    if not clean_name:
        return CollectedSignal(
            source="hackernews",
            url=None,
            content="",
            ok=False,
            error="missing company_name",
        )

    params = urlencode(
        {
            "query": clean_name,
            "tags": "story",
            "hitsPerPage": str(max_items),
        }
    )
    api_url = f"{HN_ALGOLIA_SEARCH_URL}?{params}"

    try:
        resp = await safe_http_get(
            http_client,
            api_url,
            resolver=resolver,
            timeout=timeout_seconds,
            max_bytes=500_000,
        )
    except (URLValidationError, SafeHTTPError, httpx.HTTPError) as exc:
        return CollectedSignal(
            source="hackernews",
            url=api_url,
            content="",
            ok=False,
            error=f"fetch_error: {type(exc).__name__}: {exc}",
        )

    block_reason = detect_blocked_page(resp.status_code, resp.text)
    if block_reason is not None:
        return CollectedSignal(
            source="hackernews",
            url=api_url,
            content="",
            ok=False,
            error=block_reason,
        )

    if resp.status_code != 200:
        return CollectedSignal(
            source="hackernews",
            url=api_url,
            content="",
            ok=False,
            error=f"http_{resp.status_code}",
        )

    try:
        data = json.loads(resp.text)
    except json.JSONDecodeError:
        return CollectedSignal(
            source="hackernews",
            url=api_url,
            content="",
            ok=False,
            error="json_parse_error",
        )

    hits = data.get("hits")
    if not isinstance(hits, list) or not hits:
        return CollectedSignal(
            source="hackernews",
            url=api_url,
            content="No Hacker News stories found.",
            ok=True,
        )

    lines: list[str] = []
    for hit in hits[:max_items]:
        if not isinstance(hit, dict):
            continue
        title = str(hit.get("title") or "").strip()
        if not title:
            continue
        points = hit.get("points", 0)
        comments = hit.get("num_comments", 0)
        created_at = str(hit.get("created_at") or "").strip()[:10]
        object_id = str(hit.get("objectID") or "").strip()
        hn_link = f"https://news.ycombinator.com/item?id={object_id}" if object_id else ""
        meta = f"{points} pts, {comments} comments"
        if created_at:
            meta = f"{meta}, {created_at}"
        line = f"- {title} ({meta})"
        if hn_link:
            line = f"{line} {hn_link}"
        lines.append(line)

    if not lines:
        return CollectedSignal(
            source="hackernews",
            url=api_url,
            content="No Hacker News stories found.",
            ok=True,
        )

    return CollectedSignal(
        source="hackernews",
        url=api_url,
        content=cap_text("\n".join(lines), limit=max_chars),
        ok=True,
    )

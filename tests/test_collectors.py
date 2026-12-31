"""Offline unit tests for collectors, SSRF redirect checks, robots.txt, and Wikidata."""

import asyncio
import json

import httpx

from app.collectors.base import (
    SafeHTTPError,
    check_robots_allowed,
    detect_blocked_page,
    extract_text_and_links,
    safe_http_get,
)
from app.collectors.careers import collect_careers
from app.collectors.hackernews import collect_hackernews
from app.collectors.news import collect_news
from app.collectors.website import PageSnapshot, collect_website
from app.collectors.wikidata import resolve_official_website
from app.security.url_guard import URLValidationError


def _public_resolver(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


def test_extract_text_and_links_skips_scripts_and_styles() -> None:
    html = (
        "<html><head><title>Acme Ops</title><style>body{color:red}</style></head>"
        "<body><script>evil()</script><h1>We automate freight</h1>"
        '<a href="/about">About Us</a></body></html>'
    )
    title, text, links = extract_text_and_links(html)

    assert title == "Acme Ops"
    assert "We automate freight" in text
    assert "evil()" not in text
    assert "color:red" not in text
    assert links == [("/about", "About Us")]


def test_detect_blocked_page_identifies_http_and_captcha_markers() -> None:
    assert detect_blocked_page(403, "Forbidden") == "blocked: http_403"
    assert detect_blocked_page(429, "Too many requests") == "blocked: http_429"
    assert detect_blocked_page(200, "Please verify you are human") is not None
    assert detect_blocked_page(200, "Welcome to Acme Logistics!") is None


def test_detect_blocked_page_ignores_markers_on_long_normal_pages() -> None:
    normal_page = (
        "Welcome to Acme Logistics. Our customer portal explains what to do if you see "
        "'access denied' on an expired link, and our contact form embeds g-recaptcha. "
        + ("We move freight efficiently across North America with automated tracking. " * 12)
    )
    assert len(normal_page) > 600
    assert detect_blocked_page(200, normal_page) is None
    # HTTP block status codes always reject regardless of page length.
    assert detect_blocked_page(403, normal_page) == "blocked: http_403"
    assert detect_blocked_page(429, normal_page) == "blocked: http_429"
    # Very short challenge/interstitial pages still trigger marker detection.
    assert detect_blocked_page(200, "Access Denied") == "blocked: challenge_marker (access denied)"


def test_safe_http_get_blocks_redirect_to_metadata_ip() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://start.example/":
            return httpx.Response(
                302,
                headers={"Location": "http://169.254.169.254/latest/meta-data/"},
            )
        return httpx.Response(200, text="should never reach")

    async def _run() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            try:
                await safe_http_get(client, "https://start.example/", resolver=_public_resolver)
            except URLValidationError:
                return
            raise AssertionError("Expected URLValidationError on redirect to metadata IP")

    asyncio.run(_run())


def test_safe_http_get_enforces_response_size_limit() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"a" * 2048)

    async def _run() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            try:
                await safe_http_get(
                    client,
                    "https://big.example/",
                    resolver=_public_resolver,
                    max_bytes=512,
                )
            except SafeHTTPError:
                return
            raise AssertionError("Expected SafeHTTPError on oversized response")

    asyncio.run(_run())


def test_check_robots_allowed_respects_disallow_and_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "disallowed.example":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
        return httpx.Response(404)

    async def _run() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            allowed, reason = await check_robots_allowed(
                client, "https://disallowed.example/private/page", resolver=_public_resolver
            )
            assert not allowed and reason is not None

            allowed_public, _ = await check_robots_allowed(
                client, "https://disallowed.example/about", resolver=_public_resolver
            )
            assert allowed_public

            allowed_missing, _ = await check_robots_allowed(
                client, "https://norobots.example/", resolver=_public_resolver
            )
            assert allowed_missing

    asyncio.run(_run())


def test_collect_website_and_careers_with_fake_page_fetcher() -> None:
    pages = {
        "https://acme.example": PageSnapshot(
            final_url="https://acme.example",
            status_code=200,
            title="Acme Freight",
            html=(
                "<html><head><title>Acme Freight</title></head><body>"
                "<p>We help logistics teams move cargo.</p>"
                '<a href="/about">About</a><a href="/careers">Careers</a>'
                "</body></html>"
            ),
        ),
        "https://acme.example/about": PageSnapshot(
            final_url="https://acme.example/about",
            status_code=200,
            title="About Acme",
            html="<html><body><p>Serving 200 mid-market brokers.</p></body></html>",
        ),
        "https://acme.example/careers": PageSnapshot(
            final_url="https://acme.example/careers",
            status_code=200,
            title="Careers at Acme",
            html=(
                "<html><body>"
                "<p>Hiring Operations Coordinator for manual invoice entry.</p>"
                "</body></html>"
            ),
        ),
    }

    async def fake_fetch(url: str, _timeout_ms: int) -> PageSnapshot:
        return pages[url]

    def robots_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(robots_handler)) as client:
            site = await collect_website(
                "https://acme.example",
                http_client=client,
                page_fetcher=fake_fetch,
                resolver=_public_resolver,
            )
            assert site.ok
            assert "move cargo" in site.content
            assert "200 mid-market brokers" in site.content

            careers = await collect_careers(
                "https://acme.example",
                http_client=client,
                page_fetcher=fake_fetch,
                resolver=_public_resolver,
            )
            assert careers.ok
            assert "operations" in careers.content.lower()
            assert "invoice" in careers.content.lower()

    asyncio.run(_run())


def test_collect_news_parses_rss_and_rejects_xml_entity_bomb() -> None:
    good_rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Acme raises Series A</title>
        <pubDate>Mon, 01 Dec 2026 10:00:00 GMT</pubDate>
        <source>TechCrunch</source>
      </item>
    </channel></rss>"""

    bomb_xml = """<?xml version="1.0"?>
    <!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;">]>
    <rss><channel><item><title>&lol2;</title></item></channel></rss>"""

    def handler(request: httpx.Request) -> httpx.Response:
        if "BombCo" in str(request.url):
            return httpx.Response(200, text=bomb_xml)
        return httpx.Response(200, text=good_rss)

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            ok_sig = await collect_news("Acme", http_client=client, resolver=_public_resolver)
            assert ok_sig.ok
            assert "Acme raises Series A" in ok_sig.content
            assert "TechCrunch" in ok_sig.content

            bad_sig = await collect_news("BombCo", http_client=client, resolver=_public_resolver)
            assert not bad_sig.ok
            assert bad_sig.error is not None and bad_sig.error.startswith("xml_parse_error")

    asyncio.run(_run())


def test_collect_hackernews_parses_algolia_json() -> None:
    payload = {
        "hits": [
            {
                "title": "Show HN: Acme Freight Automation",
                "points": 42,
                "num_comments": 11,
                "created_at": "2026-11-12T08:00:00Z",
                "objectID": "99999",
            }
        ]
    }

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=json.dumps(payload))

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            sig = await collect_hackernews("Acme", http_client=client, resolver=_public_resolver)
            assert sig.ok
            assert "Show HN: Acme Freight Automation" in sig.content
            assert "42 pts, 11 comments" in sig.content

    asyncio.run(_run())


def test_wikidata_lookup_verifies_match_and_rejects_ambiguous_or_mismatch() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "wbsearchentities" in url and "Ambiguous" in url:
            return httpx.Response(
                200,
                text=json.dumps(
                    {
                        "search": [
                            {"id": "Q1", "label": "Ambiguous"},
                            {"id": "Q2", "label": "Ambiguous"},
                        ]
                    }
                ),
            )
        if "wbsearchentities" in url and "Acme" in url:
            return httpx.Response(
                200,
                text=json.dumps({"search": [{"id": "Q42", "label": "Acme Corp"}]}),
            )
        if "wbgetentities" in url and "Q42" in url:
            return httpx.Response(
                200,
                text=json.dumps(
                    {
                        "entities": {
                            "Q42": {
                                "claims": {
                                    "P856": [
                                        {
                                            "mainsnak": {
                                                "datavalue": {"value": "https://acme.example"}
                                            }
                                        }
                                    ]
                                }
                            }
                        }
                    }
                ),
            )
        if url.startswith("https://acme.example"):
            return httpx.Response(
                200,
                text=(
                    "<html><head><title>Acme Official Site</title></head>"
                    "<body>Welcome</body></html>"
                ),
            )
        return httpx.Response(404)

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            found = await resolve_official_website(client, "Acme Corp", resolver=_public_resolver)
            assert found == "https://acme.example"

            ambiguous = await resolve_official_website(
                client, "Ambiguous", resolver=_public_resolver
            )
            assert ambiguous is None

    asyncio.run(_run())

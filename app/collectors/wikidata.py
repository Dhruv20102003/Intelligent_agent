"""Wikidata official website lookup (P856) with SSRF-guarded page verification."""

import json
import re
from urllib.parse import urlencode

import httpx

from app.collectors.base import (
    SafeHTTPError,
    detect_blocked_page,
    extract_text_and_links,
    safe_http_get,
)
from app.security.url_guard import Resolver, URLValidationError, async_validate_url

WIKIDATA_API_URL = "https://www.wikidata.org/w/api.php"
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_LEGAL_SUFFIXES: frozenset[str] = frozenset(
    {"inc", "incorporated", "llc", "ltd", "limited", "corp", "corporation", "co", "plc", "gmbh"}
)


def _significant_tokens(name: str) -> set[str]:
    tokens = {t for t in _TOKEN_RE.findall(name.lower()) if len(t) >= 2}
    stripped = {t for t in tokens if t not in _LEGAL_SUFFIXES}
    return stripped or tokens


def _name_matches_page(company_name: str, title: str, text: str) -> bool:
    """Return True only when all significant company-name tokens match title or intro text."""
    tokens = _significant_tokens(company_name)
    if not tokens:
        return False
    haystack = f"{title} {text[:2000]}".lower()
    matched = sum(1 for tok in tokens if tok in haystack)
    return matched == len(tokens)


def _extract_p856_url(entity: dict[str, object]) -> str | None:
    claims = entity.get("claims")
    if not isinstance(claims, dict):
        return None
    p856 = claims.get("P856")
    if not isinstance(p856, list) or not p856:
        return None
    for statement in p856:
        if not isinstance(statement, dict):
            continue
        mainsnak = statement.get("mainsnak")
        if not isinstance(mainsnak, dict):
            continue
        datavalue = mainsnak.get("datavalue")
        if not isinstance(datavalue, dict):
            continue
        value = datavalue.get("value")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


async def resolve_official_website(
    client: httpx.AsyncClient,
    company_name: str,
    *,
    resolver: Resolver | None = None,
    timeout: float = 10.0,
) -> str | None:
    """Look up a company's official website on Wikidata and verify the live page matches.

    Returns a verified URL or None when missing, ambiguous, blocked, or low-confidence.
    Never guesses a domain.
    """
    clean_name = company_name.strip()
    if not clean_name:
        return None

    search_params = urlencode(
        {
            "action": "wbsearchentities",
            "search": clean_name,
            "language": "en",
            "limit": "3",
            "format": "json",
        }
    )
    search_url = f"{WIKIDATA_API_URL}?{search_params}"

    try:
        search_resp = await safe_http_get(
            client,
            search_url,
            resolver=resolver,
            timeout=timeout,
            max_bytes=200_000,
        )
    except (URLValidationError, SafeHTTPError, httpx.HTTPError):
        return None

    if search_resp.status_code != 200:
        return None

    try:
        search_data = json.loads(search_resp.text)
    except json.JSONDecodeError:
        return None

    hits = search_data.get("search")
    if not isinstance(hits, list) or not hits:
        return None

    target_tokens = _significant_tokens(clean_name)
    exact_matches = [
        h
        for h in hits
        if isinstance(h, dict)
        and isinstance(h.get("id"), str)
        and _significant_tokens(str(h.get("label", ""))) == target_tokens
    ]
    # Refuse to guess when Wikidata returns ambiguous or weak matches.
    if len(exact_matches) != 1:
        return None

    qid = str(exact_matches[0]["id"])
    entity_params = urlencode(
        {
            "action": "wbgetentities",
            "ids": qid,
            "props": "claims",
            "format": "json",
        }
    )
    entity_url = f"{WIKIDATA_API_URL}?{entity_params}"

    try:
        entity_resp = await safe_http_get(
            client,
            entity_url,
            resolver=resolver,
            timeout=timeout,
            max_bytes=200_000,
        )
    except (URLValidationError, SafeHTTPError, httpx.HTTPError):
        return None

    if entity_resp.status_code != 200:
        return None

    try:
        entity_data = json.loads(entity_resp.text)
    except json.JSONDecodeError:
        return None

    entities = entity_data.get("entities")
    if not isinstance(entities, dict):
        return None
    entity = entities.get(qid)
    if not isinstance(entity, dict):
        return None

    candidate_url = _extract_p856_url(entity)
    if not candidate_url:
        return None

    # SSRF-validate and verify the candidate page content matches the company name.
    try:
        validated_url = await async_validate_url(candidate_url, resolver=resolver)
        page_resp = await safe_http_get(
            client,
            validated_url,
            resolver=resolver,
            timeout=timeout,
            max_bytes=500_000,
        )
    except (URLValidationError, SafeHTTPError, httpx.HTTPError):
        return None

    if page_resp.status_code != 200 or detect_blocked_page(page_resp.status_code, page_resp.text):
        return None

    title, visible_text, _links = extract_text_and_links(page_resp.text)
    if _name_matches_page(clean_name, title, visible_text):
        return page_resp.final_url
    return None

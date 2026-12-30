"""Strict SSRF guard for all outbound HTTP and Playwright requests.

Limitations / DNS-rebinding risk:
Validating DNS before connecting leaves a short time-of-check to time-of-use (TOCTOU)
window: a malicious domain with TTL=0 could return a public IP during validation and
swap to 127.0.0.1 or 169.254.169.254 when httpx or Chromium opens the socket.
Mitigating that completely requires pinning the resolved IP at socket-connect time
(custom transport / egress proxy). This residual risk is documented in the README.
"""

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

from playwright.async_api import Route

ALLOWED_SCHEMES: frozenset[str] = frozenset({"http", "https"})
ALLOWED_PORTS: frozenset[int] = frozenset({80, 443})
BLOCKED_RESOURCE_TYPES: frozenset[str] = frozenset({"image", "font", "media"})

_BLOCKED_HOSTNAMES: frozenset[str] = frozenset(
    {
        "localhost",
        "metadata.google.internal",
        "metadata.goog",
        "metadata.internal",
    }
)

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str, int], list[str]]


class URLValidationError(ValueError):
    """Raised when a URL fails SSRF safety checks."""


def _default_resolver(hostname: str, port: int) -> list[str]:
    """Resolve hostname via system DNS into deduplicated IP strings."""
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise URLValidationError(f"DNS resolution failed for host: {hostname}") from exc

    ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        raw_ip = str(sockaddr[0])
        if raw_ip not in seen:
            seen.add(raw_ip)
            ips.append(raw_ip)
    return ips


def _is_forbidden_ip(ip: IPAddress) -> bool:
    """Reject non-global, private, loopback, link-local, metadata, or mapped-IPv4 targets."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_forbidden_ip(ip.ipv4_mapped)

    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    )


def normalize_candidate_url(raw_url: str) -> str:
    """Trim whitespace and prepend https:// when a bare domain is supplied."""
    cleaned = raw_url.strip()
    if not cleaned:
        raise URLValidationError("URL is empty.")
    if "://" not in cleaned:
        cleaned = f"https://{cleaned}"
    return cleaned


def validate_url(
    raw_url: str,
    *,
    resolver: Resolver | None = None,
) -> str:
    """Validate that a URL uses http/https on port 80/443 and resolves only to public IPs.

    Returns the normalized URL string on success or raises URLValidationError.
    """
    cleaned = raw_url.strip()
    if not cleaned:
        raise URLValidationError("URL is empty.")

    try:
        parsed = urlsplit(cleaned)
    except ValueError as exc:
        raise URLValidationError("Malformed URL.") from exc

    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise URLValidationError(f"Disallowed URL scheme: {scheme or '(none)'}")

    if parsed.username is not None or parsed.password is not None:
        raise URLValidationError("URL credentials are not allowed.")

    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        raise URLValidationError("URL is missing a hostname.")

    if hostname in _BLOCKED_HOSTNAMES or hostname.endswith(".local"):
        raise URLValidationError(f"Blocked internal hostname: {hostname}")

    try:
        port = parsed.port
    except ValueError as exc:
        raise URLValidationError("Invalid URL port.") from exc

    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    if effective_port not in ALLOWED_PORTS:
        raise URLValidationError(f"Disallowed port: {effective_port}")

    # Direct IP literal check first (covers standard IPv4/IPv6).
    try:
        literal_ip = ipaddress.ip_address(hostname)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_forbidden_ip(literal_ip):
            raise URLValidationError(f"Blocked non-public IP address: {literal_ip}")
        return cleaned

    resolve_fn = _default_resolver if resolver is None else resolver
    resolved_ips = resolve_fn(hostname, effective_port)
    if not resolved_ips:
        raise URLValidationError(f"Host resolved to no IP addresses: {hostname}")

    for raw_ip in resolved_ips:
        # Strip IPv6 zone identifier (e.g., fe80::1%eth0) if present.
        ip_text = raw_ip.split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(ip_text)
        except ValueError as exc:
            raise URLValidationError(f"Invalid resolved IP address: {raw_ip}") from exc

        if _is_forbidden_ip(ip_obj):
            raise URLValidationError(f"Host {hostname} resolved to blocked IP: {ip_obj}")

    return cleaned


async def async_validate_url(
    raw_url: str,
    *,
    resolver: Resolver | None = None,
) -> str:
    """Run validate_url in a worker thread so blocking DNS never stalls the event loop."""
    return await asyncio.to_thread(validate_url, raw_url, resolver=resolver)


def build_playwright_route_handler(
    *,
    validator: Callable[[str], Awaitable[str]] | None = None,
    blocked_resource_types: frozenset[str] = BLOCKED_RESOURCE_TYPES,
) -> Callable[[Route], Awaitable[None]]:
    """Build a Playwright route interceptor that blocks heavy assets and unsafe URLs."""
    validate_fn = async_validate_url if validator is None else validator

    async def handle_route(route: Route) -> None:
        request = route.request
        if request.resource_type in blocked_resource_types:
            await route.abort("blockedbyclient")
            return

        req_url = request.url
        if req_url.startswith("data:") or req_url == "about:blank":
            await route.continue_()
            return

        try:
            await validate_fn(req_url)
        except URLValidationError:
            await route.abort("blockedbyclient")
            return

        await route.continue_()

    return handle_route

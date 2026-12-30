"""Offline security tests for the SSRF URL guard and Playwright route interceptor."""

import asyncio

import pytest

from app.security.url_guard import (
    URLValidationError,
    build_playwright_route_handler,
    validate_url,
)


def _public_resolver(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "file:///etc/passwd",
        "ftp://example.com/data",
        "javascript:alert(1)",
        "http://user:pass@example.com/",
        "http://example.com:8080/",
        "https://example.com:8443/admin",
        "http://localhost/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://printer.local/",
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1/",
        "http://10.0.0.1/",
        "http://172.16.0.5/",
        "http://192.168.1.10/",
        "http://0.0.0.0/",
        "http://[::1]/",
        "http://[::ffff:169.254.169.254]/",
        "http://[::ffff:127.0.0.1]/",
    ],
)
def test_validate_url_blocks_unsafe_targets(bad_url: str) -> None:
    with pytest.raises(URLValidationError):
        validate_url(bad_url, resolver=_public_resolver)


def test_validate_url_allows_public_http_and_https_on_standard_ports() -> None:
    assert validate_url("https://example.com/about", resolver=_public_resolver) == (
        "https://example.com/about"
    )
    assert validate_url("http://example.com:80/", resolver=_public_resolver) == (
        "http://example.com:80/"
    )
    assert validate_url("https://example.com:443/pricing", resolver=_public_resolver) == (
        "https://example.com:443/pricing"
    )


def test_validate_url_rejects_mixed_dns_records_containing_private_ip() -> None:
    def mixed_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34", "10.0.0.2"]

    with pytest.raises(URLValidationError, match="blocked IP"):
        validate_url("https://dual.example/", resolver=mixed_resolver)


def test_validate_url_rejects_decimal_ip_resolving_to_loopback() -> None:
    def decimal_resolver(host: str, _port: int) -> list[str]:
        assert host == "2130706433"
        return ["127.0.0.1"]

    with pytest.raises(URLValidationError, match="blocked IP"):
        validate_url("http://2130706433/", resolver=decimal_resolver)


def test_validate_url_rejects_empty_dns_result() -> None:
    with pytest.raises(URLValidationError, match="no IP"):
        validate_url("https://missing.example/", resolver=lambda _h, _p: [])


class _FakeRequest:
    def __init__(self, url: str, resource_type: str = "document") -> None:
        self.url = url
        self.resource_type = resource_type


class _FakeRoute:
    def __init__(self, url: str, resource_type: str = "document") -> None:
        self.request = _FakeRequest(url, resource_type)
        self.aborted: bool = False
        self.continued: bool = False

    async def abort(self, _error_code: str = "failed") -> None:
        self.aborted = True

    async def continue_(self) -> None:
        self.continued = True


def test_playwright_route_handler_blocks_assets_and_ssrf() -> None:
    async def fake_validator(url: str) -> str:
        return validate_url(url, resolver=_public_resolver)

    handler = build_playwright_route_handler(validator=fake_validator)

    async def _run() -> None:
        img_route = _FakeRoute("https://example.com/logo.png", resource_type="image")
        await handler(img_route)  # type: ignore[arg-type]
        assert img_route.aborted and not img_route.continued

        ssrf_route = _FakeRoute("http://169.254.169.254/latest/meta-data/", resource_type="xhr")
        await handler(ssrf_route)  # type: ignore[arg-type]
        assert ssrf_route.aborted and not ssrf_route.continued

        ok_route = _FakeRoute("https://example.com/about", resource_type="document")
        await handler(ok_route)  # type: ignore[arg-type]
        assert ok_route.continued and not ok_route.aborted

    asyncio.run(_run())

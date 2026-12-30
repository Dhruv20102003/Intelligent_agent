"""Constant-time Bearer token authentication for privileged API endpoints."""

import hmac

from fastapi import HTTPException, Request, status

from app.config import Settings


def _extract_bearer_token(authorization_header: str | None) -> str | None:
    if not authorization_header:
        return None
    parts = authorization_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def require_bearer_token(request: Request) -> None:
    """Verify Authorization: Bearer <token> using constant-time comparison.

    Fails closed (HTTP 503) if API_BEARER_TOKEN is not configured.
    """
    settings: Settings = request.app.state.settings
    configured = settings.api_bearer_token
    if configured is None or not configured.get_secret_value().strip():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="API authentication token is not configured.",
        )

    expected = configured.get_secret_value().strip().encode("utf-8")
    presented_raw = _extract_bearer_token(request.headers.get("authorization"))
    if presented_raw is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or malformed Bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    presented = presented_raw.encode("utf-8")
    if not hmac.compare_digest(presented, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

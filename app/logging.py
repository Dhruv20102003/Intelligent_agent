"""Structured JSON logging with automatic secret redaction."""

import logging
import re
import sys
from collections.abc import Mapping
from typing import Any

import structlog
from structlog.types import EventDict, Processor

REDACTED = "[REDACTED]"

_SENSITIVE_KEY_PARTS: tuple[str, ...] = (
    "authorization",
    "api_key",
    "apikey",
    "token",
    "secret",
    "password",
    "passwd",
    "private_key",
    "credential",
    "service_account",
    "database_url",
    "dsn",
    "cookie",
)

_SECRET_VALUE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
        REDACTED,
    ),
    (
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*"),
        f"Bearer {REDACTED}",
    ),
    (
        re.compile(r"(?i)(postgres(?:ql)?(?:\+\w+)?://[^:\s/]+:)[^@\s]+(@)"),
        rf"\1{REDACTED}\2",
    ),
    (
        re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"),
        REDACTED,
    ),
    (
        re.compile(r"\bgsk_[0-9A-Za-z]{20,}\b"),
        REDACTED,
    ),
)

_MAX_REDACT_DEPTH = 8


def _is_sensitive_key(key: object) -> bool:
    normalized = str(key).lower().replace("-", "_")
    return any(part in normalized for part in _SENSITIVE_KEY_PARTS)


def _redact_string(value: str) -> str:
    redacted = value
    for pattern, replacement in _SECRET_VALUE_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def redact_sensitive(value: Any, *, _depth: int = 0) -> Any:
    """Recursively mask sensitive dictionary keys and secret-like strings."""
    if _depth > _MAX_REDACT_DEPTH:
        return "[TRUNCATED]"

    if isinstance(value, str):
        return _redact_string(value)

    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _is_sensitive_key(key_str):
                sanitized[key_str] = REDACTED
            else:
                sanitized[key_str] = redact_sensitive(v, _depth=_depth + 1)
        return sanitized

    if isinstance(value, list):
        return [redact_sensitive(item, _depth=_depth + 1) for item in value]

    if isinstance(value, tuple):
        return tuple(redact_sensitive(item, _depth=_depth + 1) for item in value)

    return value


def _redact_event_processor(
    _logger: Any,
    _method_name: str,
    event_dict: EventDict,
) -> EventDict:
    sanitized: EventDict = {}
    for key, val in event_dict.items():
        if _is_sensitive_key(key):
            sanitized[key] = REDACTED
        else:
            sanitized[key] = redact_sensitive(val)
    return sanitized


def configure_logging(log_level: str = "INFO") -> None:
    """Configure stdlib and structlog to emit redacted JSON lines to stdout."""
    level = getattr(logging, log_level.upper(), logging.INFO)

    shared_processors: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        _redact_event_processor,
    ]

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.JSONRenderer(),
        ],
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    root_logger.setLevel(level)

    # Route uvicorn logs through the same JSON formatter so output format is uniform.
    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(logger_name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True

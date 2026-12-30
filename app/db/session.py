"""SQLAlchemy engine and session management tailored for Neon Postgres and SQLite tests."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool


def normalize_database_url(raw_url: str) -> str:
    """Ensure Postgres URLs explicitly use the psycopg v3 SQLAlchemy dialect."""
    url = raw_url.strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url.removeprefix("postgres://")
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url.removeprefix("postgresql://")
    return url


def is_neon_pooler_url(url: str) -> bool:
    """Return True when the URL targets Neon's PgBouncer pooler endpoint."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    return "-pooler." in host


def build_engine(raw_url: str, *, echo: bool = False) -> Engine:
    """Create a SQLAlchemy 2 Engine with Neon- or SQLite-appropriate settings."""
    url = normalize_database_url(raw_url)
    kwargs: dict[str, Any] = {"echo": echo, "future": True}

    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if url in ("sqlite://", "sqlite:///:memory:"):
            kwargs["poolclass"] = StaticPool
        engine = create_engine(url, **kwargs)

        @event.listens_for(engine, "connect")
        def _enable_sqlite_foreign_keys(dbapi_connection: Any, _record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        return engine

    kwargs["pool_pre_ping"] = True
    kwargs["pool_size"] = 5
    kwargs["max_overflow"] = 5

    # Neon's pooled endpoint uses PgBouncer in transaction mode, which breaks
    # session-level prepared statements unless prepare_threshold is disabled.
    if is_neon_pooler_url(url):
        kwargs["connect_args"] = {"prepare_threshold": None}

    return create_engine(url, **kwargs)


def build_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Return a configured sessionmaker bound to the provided Engine."""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@contextmanager
def session_scope(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """Provide a transactional Session scope that commits or rolls back cleanly."""
    session = session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

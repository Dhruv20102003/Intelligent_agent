"""Alembic migration environment reading DIRECT_DATABASE_URL (or DATABASE_URL)."""

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool

from app.db.models import Base
from app.db.session import build_engine, normalize_database_url

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _get_migration_url() -> str:
    """Prefer DIRECT_DATABASE_URL so DDL avoids Neon's PgBouncer transaction pooler."""
    raw_url = (
        os.environ.get("DIRECT_DATABASE_URL")
        or os.environ.get("DATABASE_URL")
        or config.get_main_option("sqlalchemy.url")
    )
    if not raw_url:
        raise RuntimeError(
            "Set DIRECT_DATABASE_URL (preferred for Neon) or DATABASE_URL before running Alembic."
        )
    return normalize_database_url(raw_url)


def run_migrations_offline() -> None:
    """Emit SQL statements without opening a database connection."""
    url = _get_migration_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations against a live database using a direct connection."""
    connectable = build_engine(_get_migration_url())
    if not connectable.url.drivername.startswith("sqlite"):
        connectable.dispose()
        from sqlalchemy import create_engine

        connectable = create_engine(_get_migration_url(), poolclass=pool.NullPool)

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

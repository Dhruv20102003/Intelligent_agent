"""SQLAlchemy 2 ORM models for companies, runs, signals, and verdicts."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

COMPANY_STATUSES: tuple[str, ...] = (
    "pending",
    "processing",
    "done",
    "failed",
    "needs_website",
)
RUN_TRIGGERS: tuple[str, ...] = ("schedule", "api", "ui", "poll")
RUN_STATUSES: tuple[str, ...] = ("running", "completed", "failed")
FIT_VALUES: tuple[str, ...] = ("fit", "not_fit", "unclear")

# Uses native JSONB on PostgreSQL and portable JSON on SQLite (unit tests).
PortableJSONB = JSON().with_variant(JSONB(), "postgresql")


def utcnow() -> datetime:
    """Return a timezone-aware UTC timestamp."""
    return datetime.now(UTC)


class Base(DeclarativeBase):
    """Declarative base shared by all ORM models and Alembic metadata."""


class Company(Base):
    """Tracked company row synced from the Google Sheet."""

    __tablename__ = "companies"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'processing', 'done', 'failed', 'needs_website')",
            name="ck_companies_status",
        ),
        CheckConstraint("attempts >= 0", name="ck_companies_attempts_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_key: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    website: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="pending",
        server_default="pending",
        index=True,
    )
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    lease_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utcnow,
        onupdate=utcnow,
    )

    signals: Mapped[list["Signal"]] = relationship(
        back_populates="company",
        cascade="all, delete-orphan",
    )
    verdicts: Mapped[list["Verdict"]] = relationship(
        back_populates="company",
        cascade="all, delete-orphan",
    )


class Run(Base):
    """Single pipeline execution record. Only one row may be running at a time."""

    __tablename__ = "runs"
    __table_args__ = (
        CheckConstraint(
            "trigger IN ('schedule', 'api', 'ui', 'poll')",
            name="ck_runs_trigger",
        ),
        CheckConstraint(
            "status IN ('running', 'completed', 'failed')",
            name="ck_runs_status",
        ),
        # Database-level lock ensuring at most one active run across processes.
        Index(
            "uq_runs_single_active",
            text("1"),
            unique=True,
            postgresql_where=text("status = 'running'"),
            sqlite_where=text("status = 'running'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trigger: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="running",
        server_default="running",
        index=True,
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utcnow,
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    counts: Mapped[dict[str, Any]] = mapped_column(
        PortableJSONB,
        nullable=False,
        default=dict,
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    signals: Mapped[list["Signal"]] = relationship(
        back_populates="run",
        cascade="all, delete-orphan",
    )
    verdicts: Mapped[list["Verdict"]] = relationship(
        back_populates="run",
        cascade="all, delete-orphan",
    )


class Signal(Base):
    """Collected public signal from a single source during a pipeline run."""

    __tablename__ = "signals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    run_id: Mapped[int] = mapped_column(
        ForeignKey("runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utcnow,
    )

    company: Mapped[Company] = relationship(back_populates="signals")
    run: Mapped[Run] = relationship(back_populates="signals")


class Verdict(Base):
    """Validated LLM judgment for a company, stored separately from Sheet sync state."""

    __tablename__ = "verdicts"
    __table_args__ = (
        CheckConstraint(
            "fit IN ('fit', 'not_fit', 'unclear')",
            name="ck_verdicts_fit",
        ),
        CheckConstraint("score >= 0 AND score <= 100", name="ck_verdicts_score_range"),
        CheckConstraint(
            "confidence >= 0.0 AND confidence <= 1.0",
            name="ck_verdicts_confidence_range",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    run_id: Mapped[int] = mapped_column(
        ForeignKey("runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    fit: Mapped[str] = mapped_column(String(16), nullable=False)
    score: Mapped[int] = mapped_column(Integer, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    reasoning: Mapped[str] = mapped_column(Text, nullable=False)
    evidence: Mapped[list[dict[str, Any]]] = mapped_column(
        PortableJSONB,
        nullable=False,
        default=list,
    )
    follow_up_question: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="",
        server_default="",
    )
    model: Mapped[str] = mapped_column(String(120), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utcnow,
    )

    company: Mapped[Company] = relationship(back_populates="verdicts")
    run: Mapped[Run] = relationship(back_populates="verdicts")

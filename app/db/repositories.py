"""Repository helpers for companies, runs, signals, and verdicts."""

import hashlib
import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import Company, Run, Signal, Verdict, utcnow

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_MAX_KEY_LEN = 255
_MAX_NAME_LEN = 300
_MAX_URL_LEN = 2048
_STALE_RUN_AFTER = timedelta(minutes=15)
_SHARED_HOSTS: frozenset[str] = frozenset(
    {
        "linkedin.com",
        "facebook.com",
        "instagram.com",
        "x.com",
        "twitter.com",
        "github.com",
    }
)


class ActiveRunExistsError(RuntimeError):
    """Raised when attempting to start a run while another run is still active."""


def normalize_website_input(website: str | None) -> str | None:
    """Clean raw website text from a Sheet cell without guessing missing domains."""
    if website is None:
        return None
    cleaned = website.strip()
    if not cleaned:
        return None
    return cleaned[:_MAX_URL_LEN]


def normalize_company_key(name: str, website: str | None) -> str:
    """Build a stable unique key: normalized domain when available, else normalized name."""
    cleaned_site = normalize_website_input(website)
    if cleaned_site:
        candidate = cleaned_site if "://" in cleaned_site else f"https://{cleaned_site}"
        try:
            parsed = urlsplit(candidate)
        except ValueError:
            parsed = None
        if parsed is not None and parsed.hostname:
            host = parsed.hostname.lower().strip(".")
            if host.startswith("www."):
                host = host.removeprefix("www.")
            if host:
                if host in _SHARED_HOSTS or any(
                    host.endswith(f".{shared}") for shared in _SHARED_HOSTS
                ):
                    path = re.sub(r"/+", "/", parsed.path.strip().lower()).rstrip("/")
                    if path:
                        return f"{host}{path}"[:_MAX_KEY_LEN]
                return host[:_MAX_KEY_LEN]

    slug = _SLUG_RE.sub("-", name.strip().lower()).strip("-")
    if not slug:
        slug = hashlib.sha256(name.strip().encode("utf-8")).hexdigest()[:16]
    return f"name:{slug}"[:_MAX_KEY_LEN]


def compute_input_hash(name: str, website: str | None) -> str:
    """Hash canonical Sheet input fields to detect real row changes on reruns."""
    payload = {
        "name": name.strip()[:_MAX_NAME_LEN],
        "website": normalize_website_input(website) or "",
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def upsert_company(
    session: Session, *, name: str, website: str | None = None
) -> tuple[Company, str]:
    """Upsert a company row by company_key.

    Returns `(company, action)` where action is `'inserted'`, `'updated'`, or `'unchanged'`.
    Unchanged rows keep their existing status/attempts so reruns remain idempotent.
    """
    clean_name = name.strip()[:_MAX_NAME_LEN]
    clean_site = normalize_website_input(website)
    company_key = normalize_company_key(clean_name, clean_site)
    input_hash = compute_input_hash(clean_name, clean_site)
    now = utcnow()

    dialect = session.get_bind().dialect.name
    values = {
        "company_key": company_key,
        "name": clean_name,
        "website": clean_site,
        "status": "pending",
        "input_hash": input_hash,
        "attempts": 0,
        "created_at": now,
        "updated_at": now,
    }

    insert_stmt: Any
    if dialect == "postgresql":
        insert_stmt = (
            pg_insert(Company)
            .values(**values)
            .on_conflict_do_nothing(index_elements=["company_key"])
        )
    elif dialect == "sqlite":
        insert_stmt = (
            sqlite_insert(Company)
            .values(**values)
            .on_conflict_do_nothing(index_elements=["company_key"])
        )
    else:
        insert_stmt = None

    inserted = False
    if insert_stmt is not None:
        result = session.execute(insert_stmt)
        if isinstance(result, CursorResult):
            inserted = (result.rowcount or 0) > 0
    else:
        existing_check = session.scalar(select(Company).where(Company.company_key == company_key))
        if existing_check is None:
            new_company = Company(**values)
            session.add(new_company)
            session.flush()
            return new_company, "inserted"

    company: Company | None = session.scalar(
        select(Company).where(Company.company_key == company_key)
    )
    if company is None:
        raise RuntimeError("Company row disappeared after upsert.")

    if inserted:
        return company, "inserted"

    if company.input_hash == input_hash:
        return company, "unchanged"

    company.name = clean_name
    company.website = clean_site
    company.input_hash = input_hash
    company.status = "pending"
    company.attempts = 0
    company.lease_until = None
    company.last_error = None
    company.updated_at = now
    session.flush()
    return company, "updated"


def claim_pending_companies(
    session: Session,
    *,
    limit: int = 10,
    lease_seconds: int = 300,
    max_attempts: int = 3,
    now: datetime | None = None,
) -> list[Company]:
    """Atomically claim pending rows or expired leases for processing."""
    current = utcnow() if now is None else now
    lease_expiry = current + timedelta(seconds=lease_seconds)

    eligible = and_(
        Company.attempts < max_attempts,
        or_(
            Company.status == "pending",
            and_(
                Company.status == "processing",
                Company.lease_until.is_not(None),
                Company.lease_until <= current,
            ),
        ),
    )

    select_ids = (
        select(Company.id)
        .where(eligible)
        .order_by(Company.updated_at.asc(), Company.id.asc())
        .limit(limit)
    )
    if session.get_bind().dialect.name == "postgresql":
        select_ids = select_ids.with_for_update(skip_locked=True)

    candidate_ids = list(session.scalars(select_ids).all())
    if not candidate_ids:
        return []

    session.execute(
        update(Company)
        .where(Company.id.in_(candidate_ids), eligible)
        .values(
            status="processing",
            lease_until=lease_expiry,
            attempts=Company.attempts + 1,
            updated_at=current,
        )
    )
    session.flush()

    claimed = list(
        session.scalars(
            select(Company)
            .where(Company.id.in_(candidate_ids), Company.status == "processing")
            .order_by(Company.id.asc())
        ).all()
    )
    return claimed


def reclaim_exhausted_leases(
    session: Session,
    *,
    max_attempts: int = 3,
    now: datetime | None = None,
) -> int:
    """Mark rows stuck in processing with expired leases and exhausted attempts as failed."""
    current = utcnow() if now is None else now
    result = session.execute(
        update(Company)
        .where(
            Company.status == "processing",
            Company.lease_until.is_not(None),
            Company.lease_until <= current,
            Company.attempts >= max_attempts,
        )
        .values(
            status="failed",
            lease_until=None,
            last_error="max_attempts_exceeded_after_lease_expiry",
            updated_at=current,
        )
    )
    session.flush()
    if isinstance(result, CursorResult):
        return int(result.rowcount or 0)
    return 0


def mark_company_status(
    session: Session,
    company_id: int,
    *,
    status: str,
    last_error: str | None = None,
    clear_lease: bool = True,
) -> Company | None:
    """Update a company's status and optionally clear its lease."""
    company = session.get(Company, company_id)
    if company is None:
        return None
    company.status = status
    company.last_error = last_error
    if clear_lease:
        company.lease_until = None
    company.updated_at = utcnow()
    session.flush()
    return company


def request_company_refresh(session: Session, company_id: int) -> Company | None:
    """Reset a company back to pending for a manual forced refresh."""
    company = session.get(Company, company_id)
    if company is None:
        return None
    company.status = "pending"
    company.attempts = 0
    company.lease_until = None
    company.last_error = None
    company.updated_at = utcnow()
    session.flush()
    return company


def create_run(session: Session, *, trigger: str) -> Run:
    """Create a new running Run record, enforcing the single-active-run DB constraint."""
    now = utcnow()
    session.execute(
        update(Run)
        .where(Run.status == "running", Run.started_at < now - _STALE_RUN_AFTER)
        .values(
            status="failed",
            finished_at=now,
            error="Run timed out after exceeding stale run limit.",
        )
        .execution_options(synchronize_session=False)
    )
    run = Run(trigger=trigger, status="running", started_at=now, counts={})
    session.add(run)
    try:
        session.flush()
    except IntegrityError as exc:
        session.rollback()
        raise ActiveRunExistsError("Another pipeline run is already active.") from exc
    return run


def finish_run(
    session: Session,
    run_id: int,
    *,
    status: str,
    counts: dict[str, Any] | None = None,
    error: str | None = None,
) -> Run | None:
    """Mark a run completed or failed with summary counts."""
    run = session.get(Run, run_id)
    if run is None:
        return None
    run.status = status
    run.finished_at = utcnow()
    if counts is not None:
        run.counts = counts
    run.error = error
    session.flush()
    return run


def save_signals(
    session: Session,
    *,
    company_id: int,
    run_id: int,
    items: Sequence[dict[str, Any]],
) -> list[Signal]:
    """Persist collected signal records for a company within a run."""
    now = utcnow()
    created: list[Signal] = []
    for item in items:
        signal = Signal(
            company_id=company_id,
            run_id=run_id,
            source=str(item["source"]),
            url=item.get("url"),
            content=str(item.get("content", "")),
            ok=bool(item.get("ok", True)),
            error=item.get("error"),
            fetched_at=item.get("fetched_at", now),
        )
        session.add(signal)
        created.append(signal)
    session.flush()
    return created


def save_verdict(
    session: Session,
    *,
    company_id: int,
    run_id: int,
    fit: str,
    score: int,
    confidence: float,
    reasoning: str,
    evidence: list[dict[str, Any]],
    follow_up_question: str,
    model: str,
    prompt_version: str,
) -> Verdict:
    """Persist a validated LLM verdict (unsynced until written back to the Sheet)."""
    verdict = Verdict(
        company_id=company_id,
        run_id=run_id,
        fit=fit,
        score=score,
        confidence=confidence,
        reasoning=reasoning,
        evidence=evidence,
        follow_up_question=follow_up_question,
        model=model,
        prompt_version=prompt_version,
        synced_at=None,
        created_at=utcnow(),
    )
    session.add(verdict)
    session.flush()
    return verdict


def mark_verdict_synced(
    session: Session,
    verdict_id: int,
    *,
    synced_at: datetime | None = None,
) -> Verdict | None:
    """Record that a verdict was successfully written to the Google Sheet."""
    verdict = session.get(Verdict, verdict_id)
    if verdict is None:
        return None
    verdict.synced_at = datetime.now(UTC) if synced_at is None else synced_at
    session.flush()
    return verdict


def list_unsynced_verdicts(session: Session, *, limit: int = 50) -> list[Verdict]:
    """Return verdicts that still need to be synced to the Google Sheet."""
    return list(
        session.scalars(
            select(Verdict)
            .where(Verdict.synced_at.is_(None))
            .order_by(Verdict.created_at.asc(), Verdict.id.asc())
            .limit(limit)
        ).all()
    )


def list_companies(
    session: Session,
    *,
    status: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[Company]:
    """List companies with optional status filtering."""
    stmt = select(Company).order_by(Company.updated_at.desc(), Company.id.desc())
    if status is not None:
        stmt = stmt.where(Company.status == status)
    return list(session.scalars(stmt.limit(limit).offset(offset)).all())


def get_latest_verdict(session: Session, company_id: int) -> Verdict | None:
    """Return the most recent verdict for a company, if any."""
    return session.scalar(
        select(Verdict)
        .where(Verdict.company_id == company_id)
        .order_by(Verdict.created_at.desc(), Verdict.id.desc())
        .limit(1)
    )


def list_signals_for_company(
    session: Session,
    company_id: int,
    *,
    run_id: int | None = None,
) -> list[Signal]:
    """Return signals for a company, optionally scoped to one run."""
    stmt = select(Signal).where(Signal.company_id == company_id)
    if run_id is not None:
        stmt = stmt.where(Signal.run_id == run_id)
    stmt = stmt.order_by(Signal.fetched_at.desc(), Signal.id.desc())
    return list(session.scalars(stmt).all())


def release_company_for_retry(
    session: Session,
    company_id: int,
    *,
    error: str,
    refund_attempt: bool = False,
) -> Company | None:
    """Return a processing row back to pending so a later run retries it."""
    company = session.get(Company, company_id)
    if company is None:
        return None
    company.status = "pending"
    company.lease_until = None
    company.last_error = error
    if refund_attempt and company.attempts > 0:
        company.attempts -= 1
    company.updated_at = utcnow()
    session.flush()
    return company


def set_company_website(session: Session, company_id: int, website: str) -> Company | None:
    """Store a verified Wikidata website without changing input_hash from the Sheet."""
    company = session.get(Company, company_id)
    if company is None:
        return None
    company.website = normalize_website_input(website)
    company.updated_at = utcnow()
    session.flush()
    return company


def get_unsynced_verdicts_with_company(
    session: Session,
    *,
    limit: int = 100,
) -> list[tuple[Verdict, Company]]:
    """Return (Verdict, Company) pairs whose Sheet sync has not completed yet."""
    rows = session.execute(
        select(Verdict, Company)
        .join(Company, Verdict.company_id == Company.id)
        .where(Verdict.synced_at.is_(None))
        .order_by(Verdict.created_at.asc(), Verdict.id.asc())
        .limit(limit)
    ).all()
    return [(verdict, company) for verdict, company in rows]


def count_verdicts_since(session: Session, since: datetime) -> int:
    """Count verdicts created since the given UTC timestamp (persistent daily cap)."""
    value = session.scalar(select(func.count(Verdict.id)).where(Verdict.created_at >= since))
    return int(value or 0)


def get_latest_run(session: Session) -> Run | None:
    """Return the most recent pipeline run."""
    return session.scalar(select(Run).order_by(Run.started_at.desc(), Run.id.desc()).limit(1))

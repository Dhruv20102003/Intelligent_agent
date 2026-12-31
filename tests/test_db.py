"""Tests for SQLAlchemy models, Alembic migrations, and repository helpers."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import Base, Company, Run, Verdict
from app.db.repositories import (
    ActiveRunExistsError,
    claim_pending_companies,
    create_run,
    finish_run,
    get_latest_run,
    get_latest_verdict,
    list_companies,
    list_signals_for_company,
    list_unsynced_verdicts,
    mark_company_status,
    mark_verdict_synced,
    normalize_company_key,
    reclaim_exhausted_leases,
    request_company_refresh,
    save_signals,
    save_verdict,
    upsert_company,
)
from app.db.session import (
    build_engine,
    build_session_factory,
    is_neon_pooler_url,
    normalize_database_url,
    session_scope,
)


@pytest.fixture()
def session_factory() -> sessionmaker[Session]:
    engine = build_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return build_session_factory(engine)


def test_normalize_database_url_and_pooler_detection() -> None:
    assert normalize_database_url("postgres://u:p@h/db") == "postgresql+psycopg://u:p@h/db"
    assert normalize_database_url("postgresql://u:p@h/db") == "postgresql+psycopg://u:p@h/db"
    assert (
        normalize_database_url("postgresql+psycopg://u:p@h/db") == "postgresql+psycopg://u:p@h/db"
    )
    assert normalize_database_url("sqlite:///:memory:") == "sqlite:///:memory:"

    assert is_neon_pooler_url(
        "postgresql+psycopg://u:p@ep-abc-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require"
    )
    assert not is_neon_pooler_url(
        "postgresql+psycopg://u:p@ep-abc.us-east-2.aws.neon.tech/neondb?sslmode=require"
    )
    assert not is_neon_pooler_url("sqlite:///:memory:")


def test_normalize_company_key() -> None:
    assert normalize_company_key("Acme", "https://WWW.Acme.com/about?ref=1") == "acme.com"
    assert normalize_company_key("Acme", "acme.com") == "acme.com"
    assert normalize_company_key("Acme Ops, Inc.", None) == "name:acme-ops-inc"
    assert normalize_company_key("Acme Ops, Inc.", "   ") == "name:acme-ops-inc"


def test_normalize_company_key_includes_path_for_shared_hosts() -> None:
    assert (
        normalize_company_key("Acme", "https://www.linkedin.com/company/acme/?trk=1")
        == "linkedin.com/company/acme"
    )
    assert (
        normalize_company_key("Beta", "https://linkedin.com/company/beta")
        == "linkedin.com/company/beta"
    )
    assert (
        normalize_company_key("Acme", "https://github.com/AcmeOrg/Tool/")
        == "github.com/acmeorg/tool"
    )
    assert normalize_company_key("Acme", "https://twitter.com/acmehq") == "twitter.com/acmehq"
    assert normalize_company_key("Acme", "https://x.com/acmehq") == "x.com/acmehq"
    assert normalize_company_key("Acme", "https://facebook.com/acme") == "facebook.com/acme"
    assert normalize_company_key("Acme", "https://instagram.com/acme/") == "instagram.com/acme"
    # Regular domains remain unchanged (host only, ignoring path).
    assert normalize_company_key("Acme", "https://www.acme.com/pricing") == "acme.com"


def test_upsert_company_is_idempotent_and_resets_on_change(
    session_factory: sessionmaker[Session],
) -> None:
    with session_scope(session_factory) as session:
        company, action = upsert_company(session, name="Acme Corp", website="https://acme.com")
        assert action == "inserted"
        assert company.company_key == "acme.com"
        assert company.status == "pending"

        company.status = "done"
        company.attempts = 2
        session.flush()

    with session_scope(session_factory) as session:
        company, action = upsert_company(session, name="Acme Corp", website="https://acme.com")
        assert action == "unchanged"
        assert company.status == "done"
        assert company.attempts == 2

    with session_scope(session_factory) as session:
        company, action = upsert_company(
            session, name="Acme Corporation", website="https://acme.com"
        )
        assert action == "updated"
        assert company.status == "pending"
        assert company.attempts == 0
        assert company.name == "Acme Corporation"


def test_claim_pending_companies_handles_leases_and_max_attempts(
    session_factory: sessionmaker[Session],
) -> None:
    t0 = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)

    with session_scope(session_factory) as session:
        c1, _ = upsert_company(session, name="Alpha", website="https://alpha.example")
        c2, _ = upsert_company(session, name="Beta", website="https://beta.example")
        c3, _ = upsert_company(session, name="Gamma", website="https://gamma.example")
        c3.attempts = 3
        session.flush()
        c1_id, c2_id = c1.id, c2.id

    with session_scope(session_factory) as session:
        claimed = claim_pending_companies(session, limit=1, lease_seconds=60, now=t0)
        assert [c.id for c in claimed] == [c1_id]
        assert claimed[0].status == "processing"
        assert claimed[0].attempts == 1

    # Before lease expiry, c1 must not be claimed again; c2 is claimed next.
    with session_scope(session_factory) as session:
        claimed = claim_pending_companies(
            session, limit=5, lease_seconds=60, now=t0 + timedelta(seconds=30)
        )
        assert [c.id for c in claimed] == [c2_id]

    # After lease expiry, c1 and c2 are reclaimed and attempts increment.
    with session_scope(session_factory) as session:
        reclaimed = claim_pending_companies(
            session, limit=5, lease_seconds=60, now=t0 + timedelta(seconds=120)
        )
        assert [c.id for c in reclaimed] == [c1_id, c2_id]
        assert all(c.attempts == 2 for c in reclaimed)

    # Exhaust attempts on c1 with an expired lease -> reclaim_exhausted_leases marks failed.
    with session_scope(session_factory) as session:
        c1_row = session.get(Company, c1_id)
        assert c1_row is not None
        c1_row.attempts = 3
        c1_row.lease_until = t0
        session.flush()

    with session_scope(session_factory) as session:
        failed_count = reclaim_exhausted_leases(
            session, max_attempts=3, now=t0 + timedelta(seconds=10)
        )
        assert failed_count == 1
        c1_row = session.get(Company, c1_id)
        assert c1_row is not None
        assert c1_row.status == "failed"
        assert c1_row.lease_until is None


def test_single_active_run_enforced_by_database(
    session_factory: sessionmaker[Session],
) -> None:
    with session_scope(session_factory) as session:
        run = create_run(session, trigger="api")
        run_id = run.id

    with pytest.raises(ActiveRunExistsError), session_scope(session_factory) as session:
        create_run(session, trigger="schedule")

    with session_scope(session_factory) as session:
        finish_run(session, run_id, status="completed", counts={"processed": 1})

    with session_scope(session_factory) as session:
        next_run = create_run(session, trigger="poll")
        assert next_run.id != run_id
        latest = get_latest_run(session)
        assert latest is not None
        assert latest.id == next_run.id


def test_create_run_marks_stale_running_run_failed(
    session_factory: sessionmaker[Session],
) -> None:
    stale_started_at = datetime.now(UTC) - timedelta(minutes=16)
    with session_scope(session_factory) as session:
        stale_run = Run(
            trigger="api",
            status="running",
            started_at=stale_started_at,
            counts={},
        )
        session.add(stale_run)
        session.flush()
        stale_run_id = stale_run.id

    with session_scope(session_factory) as session:
        new_run = create_run(session, trigger="schedule")
        new_run_id = new_run.id
        assert new_run.status == "running"
        assert new_run_id != stale_run_id

    with session_scope(session_factory) as session:
        reloaded_stale = session.get(Run, stale_run_id)
        assert reloaded_stale is not None
        assert reloaded_stale.status == "failed"
        assert reloaded_stale.finished_at is not None
        assert reloaded_stale.error is not None
        assert "timed out" in reloaded_stale.error.lower()


def test_create_run_rejects_recent_running_run(
    session_factory: sessionmaker[Session],
) -> None:
    recent_started_at = datetime.now(UTC) - timedelta(minutes=5)
    with session_scope(session_factory) as session:
        recent_run = Run(
            trigger="api",
            status="running",
            started_at=recent_started_at,
            counts={},
        )
        session.add(recent_run)
        session.flush()
        recent_run_id = recent_run.id

    with pytest.raises(ActiveRunExistsError), session_scope(session_factory) as session:
        create_run(session, trigger="schedule")

    with session_scope(session_factory) as session:
        reloaded_recent = session.get(Run, recent_run_id)
        assert reloaded_recent is not None
        assert reloaded_recent.status == "running"
        assert reloaded_recent.finished_at is None


def test_signals_verdicts_sync_and_refresh(
    session_factory: sessionmaker[Session],
) -> None:
    with session_scope(session_factory) as session:
        company, _ = upsert_company(session, name="Delta", website="https://delta.example")
        run = create_run(session, trigger="api")
        signals = save_signals(
            session,
            company_id=company.id,
            run_id=run.id,
            items=[
                {
                    "source": "website",
                    "url": "https://delta.example",
                    "content": "Manual invoice processing for logistics teams.",
                    "ok": True,
                }
            ],
        )
        verdict = save_verdict(
            session,
            company_id=company.id,
            run_id=run.id,
            fit="fit",
            score=75,
            confidence=0.4,
            reasoning="Clear manual workflow mentioned.",
            evidence=[
                {
                    "claim": "Manual invoice processing",
                    "signal_id": signals[0].id,
                    "quote": "Manual invoice processing",
                }
            ],
            follow_up_question="How many invoices do you process weekly?",
            model="fake-model",
            prompt_version="v1",
        )
        company_id, run_id, verdict_id = company.id, run.id, verdict.id
        mark_company_status(session, company_id, status="done")

    with session_scope(session_factory) as session:
        assert len(list_companies(session, status="done")) == 1
        assert len(list_signals_for_company(session, company_id, run_id=run_id)) == 1
        unsynced = list_unsynced_verdicts(session)
        assert [v.id for v in unsynced] == [verdict_id]

        mark_verdict_synced(session, verdict_id)
        assert list_unsynced_verdicts(session) == []

        latest_verdict = get_latest_verdict(session, company_id)
        assert latest_verdict is not None
        assert latest_verdict.synced_at is not None

        refreshed = request_company_refresh(session, company_id)
        assert refreshed is not None
        assert refreshed.status == "pending"
        assert refreshed.attempts == 0


def test_verdict_check_constraints_reject_out_of_range_values(
    session_factory: sessionmaker[Session],
) -> None:
    with session_scope(session_factory) as session:
        company, _ = upsert_company(session, name="CheckCo", website="https://check.example")
        run = create_run(session, trigger="api")
        company_id, run_id = company.id, run.id

    with pytest.raises(IntegrityError), session_scope(session_factory) as session:
        session.add(
            Verdict(
                company_id=company_id,
                run_id=run_id,
                fit="fit",
                score=150,
                confidence=0.5,
                reasoning="Invalid score",
                evidence=[],
                follow_up_question="",
                model="test",
                prompt_version="v1",
            )
        )
        session.flush()


def test_alembic_initial_migration_upgrade_and_downgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "migration_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    monkeypatch.setenv("DIRECT_DATABASE_URL", db_url)

    repo_root = Path(__file__).resolve().parent.parent
    alembic_cfg = Config(str(repo_root / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(repo_root / "migrations"))

    command.upgrade(alembic_cfg, "head")
    engine = build_engine(db_url)
    tables = set(inspect(engine).get_table_names())
    assert {"companies", "runs", "signals", "verdicts", "alembic_version"}.issubset(tables)
    engine.dispose()

    command.downgrade(alembic_cfg, "base")
    engine = build_engine(db_url)
    remaining = set(inspect(engine).get_table_names())
    assert {"companies", "runs", "signals", "verdicts"}.isdisjoint(remaining)
    engine.dispose()

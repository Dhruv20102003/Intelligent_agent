"""Tests for FastAPI routes, Bearer auth, rate limiting, security headers, and XSS escaping."""

import html

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.orm import Session, sessionmaker

from app.api.rate_limit import CooldownRateLimiter
from app.api.routes import AppServices
from app.config import Settings
from app.db.models import Base
from app.db.repositories import (
    create_run,
    finish_run,
    mark_company_status,
    save_signals,
    save_verdict,
    upsert_company,
)
from app.db.session import build_engine, build_session_factory, session_scope
from app.main import create_app


def _make_services(
    *,
    clock_value: list[float] | None = None,
    recorded_runs: list[tuple[int, str]] | None = None,
) -> tuple[AppServices, sessionmaker[Session]]:
    engine = build_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    sf = build_session_factory(engine)
    now_box = clock_value if clock_value is not None else [1000.0]
    runs_box = recorded_runs if recorded_runs is not None else []

    async def fake_executor(run_id: int, trigger: str) -> None:
        runs_box.append((run_id, trigger))
        with session_scope(sf) as session:
            finish_run(session, run_id, status="completed", counts={"done": 0})

    services = AppServices(
        session_factory=sf,
        rate_limiter=CooldownRateLimiter(cooldown_seconds=120.0, clock=lambda: now_box[0]),
        run_executor=fake_executor,
    )
    return services, sf


def test_api_runs_requires_bearer_token_and_fails_closed() -> None:
    services, _sf = _make_services()

    # No API_BEARER_TOKEN configured -> 503 fail-closed.
    unauth_app = create_app(
        settings=Settings(
            _env_file=None,  # type: ignore[call-arg]
            app_env="test",
            log_level="WARNING",
            enable_internal_poller=False,
        ),
        services=services,
    )
    with TestClient(unauth_app) as client:
        assert client.post("/api/runs").status_code == 503

    token = "test-bearer-token-value-123"
    app = create_app(
        settings=Settings(
            _env_file=None,  # type: ignore[call-arg]
            app_env="test",
            log_level="WARNING",
            enable_internal_poller=False,
            api_bearer_token=SecretStr(token),
        ),
        services=services,
    )
    with TestClient(app) as client:
        assert client.post("/api/runs").status_code == 401
        assert (
            client.post("/api/runs", headers={"Authorization": "Bearer wrong"}).status_code == 401
        )
        ok = client.post("/api/runs", headers={"Authorization": f"Bearer {token}"})
        assert ok.status_code == 202
        body = ok.json()
        assert body["status"] == "running"
        assert isinstance(body["run_id"], int)

        status_resp = client.get(f"/api/runs/{body['run_id']}")
        assert status_resp.status_code == 200
        assert client.get("/api/runs/9999").status_code == 404


def test_api_runs_returns_409_when_another_run_is_active() -> None:
    services, sf = _make_services()
    with session_scope(sf) as session:
        create_run(session, trigger="schedule")

    token = "active-run-test-token"
    app = create_app(
        settings=Settings(
            _env_file=None,  # type: ignore[call-arg]
            app_env="test",
            log_level="WARNING",
            enable_internal_poller=False,
            api_bearer_token=SecretStr(token),
        ),
        services=services,
    )
    with TestClient(app) as client:
        resp = client.post("/api/runs", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 409


def test_companies_endpoints_filter_detail_and_refresh() -> None:
    services, sf = _make_services()
    with session_scope(sf) as session:
        c1, _ = upsert_company(session, name="Acme Corp", website="https://acme.example")
        c2, _ = upsert_company(session, name="Beta Corp", website="https://beta.example")
        run = create_run(session, trigger="api")
        sigs = save_signals(
            session,
            company_id=c1.id,
            run_id=run.id,
            items=[{"source": "website", "url": "https://acme.example", "content": "hi"}],
        )
        save_verdict(
            session,
            company_id=c1.id,
            run_id=run.id,
            fit="fit",
            score=72,
            confidence=0.4,
            reasoning="Looks good.",
            evidence=[{"claim": "Greeting", "signal_id": sigs[0].id, "quote": "hi"}],
            follow_up_question="Scale?",
            model="fake",
            prompt_version="v1",
        )
        mark_company_status(session, c1.id, status="done")
        c1_id, _c2_id = c1.id, c2.id

    token = "refresh-test-token"
    app = create_app(
        settings=Settings(
            _env_file=None,  # type: ignore[call-arg]
            app_env="test",
            log_level="WARNING",
            enable_internal_poller=False,
            api_bearer_token=SecretStr(token),
        ),
        services=services,
    )
    with TestClient(app) as client:
        all_rows = client.get("/api/companies").json()
        assert len(all_rows) == 2

        done_rows = client.get("/api/companies?status=done").json()
        assert len(done_rows) == 1
        assert done_rows[0]["name"] == "Acme Corp"

        assert client.get("/api/companies?status=bogus").status_code == 422

        detail = client.get(f"/api/companies/{c1_id}")
        assert detail.status_code == 200
        assert len(detail.json()["signals"]) == 1
        assert detail.json()["verdict"]["fit"] == "fit"
        assert client.get("/api/companies/9999").status_code == 404

        assert client.post(f"/api/companies/{c1_id}/refresh").status_code == 401
        refreshed = client.post(
            f"/api/companies/{c1_id}/refresh",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert refreshed.status_code == 200
        assert refreshed.json()["status"] == "pending"


def test_dashboard_escapes_xss_hides_token_and_sets_security_headers() -> None:
    services, sf = _make_services()
    xss = "<script>alert(1)</script>"
    token = "super-secret-api-token-must-never-appear"

    with session_scope(sf) as session:
        c, _ = upsert_company(session, name=f"Evil {xss}", website="https://evil.example")
        run = create_run(session, trigger="api")
        sigs = save_signals(
            session,
            company_id=c.id,
            run_id=run.id,
            items=[{"source": "website", "url": "https://evil.example", "content": xss}],
        )
        save_verdict(
            session,
            company_id=c.id,
            run_id=run.id,
            fit="unclear",
            score=10,
            confidence=0.2,
            reasoning=f"Reason {xss}",
            evidence=[{"claim": f"Claim {xss}", "signal_id": sigs[0].id, "quote": xss}],
            follow_up_question=f"Ask {xss}",
            model="fake",
            prompt_version="v1",
        )
        mark_company_status(session, c.id, status="done", last_error=f"Err {xss}")

    app = create_app(
        settings=Settings(
            _env_file=None,  # type: ignore[call-arg]
            app_env="test",
            log_level="WARNING",
            enable_internal_poller=False,
            api_bearer_token=SecretStr(token),
        ),
        services=services,
    )
    with TestClient(app) as client:
        resp = client.get("/")
        assert resp.status_code == 200
        body = resp.text
        assert xss not in body
        assert html.escape(xss) in body
        assert token not in body
        assert resp.headers["X-Content-Type-Options"] == "nosniff"
        assert resp.headers["X-Frame-Options"] == "DENY"
        assert resp.headers["Referrer-Policy"] == "no-referrer"
        assert "Content-Security-Policy" in resp.headers


def test_ui_run_now_button_is_rate_limited_to_once_per_2_minutes() -> None:
    clock = [1000.0]
    services, _sf = _make_services(clock_value=clock)
    app = create_app(
        settings=Settings(
            _env_file=None,  # type: ignore[call-arg]
            app_env="test",
            log_level="WARNING",
            enable_internal_poller=False,
        ),
        services=services,
    )
    with TestClient(app) as client:
        first = client.post("/ui/runs", follow_redirects=False)
        assert first.status_code == 303
        assert first.headers["location"] == "/?notice=started"

        # 30 seconds later -> blocked with 429.
        clock[0] += 30.0
        second = client.post("/ui/runs", follow_redirects=False)
        assert second.status_code == 429
        assert "90s" in second.text

        # After 2 full minutes -> allowed again.
        clock[0] += 90.0
        third = client.post("/ui/runs", follow_redirects=False)
        assert third.status_code == 303
        assert third.headers["location"] == "/?notice=started"


def test_static_dashboard_js_served_and_csp_unchanged() -> None:
    expected_csp = (
        "default-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'"
    )
    services, _sf = _make_services()
    app = create_app(
        settings=Settings(
            _env_file=None,  # type: ignore[call-arg]
            app_env="test",
            log_level="WARNING",
            enable_internal_poller=False,
        ),
        services=services,
    )
    with TestClient(app) as client:
        js_resp = client.get("/static/dashboard.js")
        assert js_resp.status_code == 200
        assert "javascript" in js_resp.headers["content-type"].lower()
        assert "DOMParser" in js_resp.text
        assert "innerHTML" not in js_resp.text.replace("no innerHTML", "")
        assert js_resp.headers["Content-Security-Policy"] == expected_csp

        html_resp = client.get("/")
        assert html_resp.status_code == 200
        assert html_resp.headers["Content-Security-Policy"] == expected_csp
        body = html_resp.text
        assert '<script src="/static/dashboard.js" defer></script>' in body
        assert "<noscript>" in body and 'http-equiv="refresh"' in body
        assert "onclick=" not in body.lower()
        assert "<script>" not in body.lower()

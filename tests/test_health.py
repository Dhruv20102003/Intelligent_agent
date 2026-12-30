"""Tests for the /healthz liveness endpoint."""

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def test_healthz_returns_ok() -> None:
    settings = Settings(app_env="test", log_level="WARNING", run_browser_smoke_on_startup=False)
    app = create_app(settings=settings)

    with TestClient(app) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}

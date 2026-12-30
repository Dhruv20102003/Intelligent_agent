"""Tests for Pydantic application configuration."""

import pytest
from pydantic import ValidationError

from app.config import Settings


def test_settings_defaults() -> None:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.app_name == "company-intelligence-agent"
    assert settings.app_env == "development"
    assert settings.log_level == "INFO"
    assert settings.port == 10000
    assert settings.run_browser_smoke_on_startup is False


def test_settings_reads_and_normalizes_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "Production")
    monkeypatch.setenv("LOG_LEVEL", "debug")
    monkeypatch.setenv("PORT", "8080")
    monkeypatch.setenv("RUN_BROWSER_SMOKE_ON_STARTUP", "true")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.app_env == "production"
    assert settings.log_level == "DEBUG"
    assert settings.port == 8080
    assert settings.run_browser_smoke_on_startup is True


def test_settings_rejects_invalid_log_level(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "LOUD")

    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]

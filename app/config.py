"""Application configuration loaded from environment variables."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

AppEnv = Literal["development", "test", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class Settings(BaseSettings):
    """Runtime settings validated at startup using Pydantic v2."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "company-intelligence-agent"
    app_env: AppEnv = "development"
    log_level: LogLevel = "INFO"
    port: int = Field(default=10000, ge=1, le=65535)
    run_browser_smoke_on_startup: bool = False

    database_url: SecretStr | None = None
    direct_database_url: SecretStr | None = None

    google_sheet_id: str | None = None
    google_sheet_worksheet: str | None = None
    google_service_account_json: SecretStr | None = None
    max_sheet_rows_per_run: int = Field(default=500, ge=1, le=5000)

    gemini_api_key: SecretStr | None = None
    gemini_model: str | None = None
    groq_api_key: SecretStr | None = None
    groq_model: str | None = None
    max_llm_calls_per_day: int = Field(default=100, ge=1, le=10000)
    fit_config_path: str = "config/fit.yaml"

    api_bearer_token: SecretStr | None = None
    enable_internal_poller: bool = True
    poll_interval_seconds: int = Field(default=60, ge=15, le=3600)
    ui_run_cooldown_seconds: int = Field(default=120, ge=1, le=3600)

    @field_validator("app_env", mode="before")
    @classmethod
    def normalize_app_env(cls, value: object) -> object:
        """Accept mixed-case environment names such as 'Production'."""
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def normalize_log_level(cls, value: object) -> object:
        """Accept mixed-case log levels such as 'info'."""
        if isinstance(value, str):
            return value.strip().upper()
        return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance for the current process."""
    return Settings()

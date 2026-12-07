"""Application-layer configuration separated from AI/extraction settings."""

import secrets
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from config.settings import DEFAULT_DATABASE_PATH, DEFAULT_MAX_PDF_SIZE_MB


class AppSettings(BaseSettings):
    """HTTP application, session, and upload settings loaded from env/.env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "LabBuddy"
    app_version: str = "1.0.0"
    environment: str = "development"
    log_level: str = "INFO"
    database_path: str = DEFAULT_DATABASE_PATH
    max_upload_size_mb: int = DEFAULT_MAX_PDF_SIZE_MB
    session_ttl_hours: int = 24
    auth_rate_limit_max_attempts: int = 15
    auth_rate_limit_window_seconds: int = 60
    secret_key: str = Field(default_factory=lambda: secrets.token_urlsafe(32))
    cors_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:8000", "http://127.0.0.1:8000"]
    )


@lru_cache(maxsize=1)
def get_app_settings() -> AppSettings:
    """Return cached application settings instance."""
    return AppSettings()

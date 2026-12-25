"""Application-layer configuration separated from AI/extraction settings."""

import secrets
from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from config.settings import DEFAULT_DATABASE_PATH, DEFAULT_MAX_PDF_SIZE_MB

MIN_PRODUCTION_SECRET_LENGTH = 32
_INSECURE_SECRET_VALUES = frozenset(
    {
        "replace_with_a_long_random_secret_in_production",
        "replace_with_a_long_random_secret",
        "changeme",
        "secret",
        "dev-secret",
        "test-secret",
        "your_secret_key_here",
    }
)


class AppSettings(BaseSettings):
    """HTTP application, session, and upload settings loaded from env/.env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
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
    mutation_permit_ttl_seconds: float = Field(default=60.0, gt=0.0, le=3600.0)
    reset_drain_timeout_seconds: float = Field(default=5.0, ge=0.0, le=120.0)
    reset_lease_seconds: float = Field(default=30.0, gt=0.0, le=600.0)
    enable_startup_reset_recovery: bool = True
    secret_key: str = ""
    cors_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:8000", "http://127.0.0.1:8000"]
    )

    @model_validator(mode="after")
    def validate_secret_configuration(self) -> "AppSettings":
        """Enforce explicit high-entropy SECRET_KEY in production; preserve ephemeral key in dev/test."""
        env = self.environment.strip().lower()
        cleaned = self.secret_key.strip()
        if env == "production":
            lowered = cleaned.lower()
            if (
                not cleaned
                or lowered in _INSECURE_SECRET_VALUES
                or "replace_with" in lowered
                or len(cleaned) < MIN_PRODUCTION_SECRET_LENGTH
            ):
                raise ValueError(
                    "SECRET_KEY must be explicitly set to a random string of at least "
                    f"{MIN_PRODUCTION_SECRET_LENGTH} characters when ENVIRONMENT=production."
                )
            self.secret_key = cleaned
        elif not cleaned:
            self.secret_key = secrets.token_urlsafe(32)
        return self


@lru_cache(maxsize=1)
def get_app_settings() -> AppSettings:
    """Return cached application settings instance."""
    return AppSettings()

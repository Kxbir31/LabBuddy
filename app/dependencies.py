"""FastAPI dependency injection providers for settings, repository, and services."""

from pathlib import Path

from fastapi import Depends

from app.config import AppSettings, get_app_settings
from config.settings import Settings, get_settings
from database.repository import ReportRepository


def get_ai_settings() -> Settings:
    """Provide AI/extraction Settings instance."""
    return get_settings()


def get_repository(
    app_settings: AppSettings = Depends(get_app_settings),
) -> ReportRepository:
    """Provide ReportRepository bound to configured database path."""
    return ReportRepository(Path(app_settings.database_path))

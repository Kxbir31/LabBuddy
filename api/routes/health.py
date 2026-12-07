"""Health-check endpoints for application and dependency readiness."""

import sqlite3
from pathlib import Path

from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse

from api.schemas.common import ApiError, ApiResponse, HealthData
from app.config import AppSettings, get_app_settings
from app.dependencies import get_ai_settings
from config.settings import Settings
from database.connection import open_connection

router = APIRouter(tags=["health"])


def _check_database(db_path: Path) -> bool:
    """Verify SQLite connectivity without exposing internal paths or schema details."""
    connection: sqlite3.Connection | None = None
    try:
        connection = open_connection(db_path)
        connection.execute("SELECT 1;").fetchone()
        return True
    except Exception:
        return False
    finally:
        if connection is not None:
            connection.close()


def _build_health_response(
    app_settings: AppSettings,
    ai_settings: Settings,
) -> JSONResponse:
    db_ok = _check_database(Path(app_settings.database_path))
    ai_configured = bool(ai_settings.groq_api_key and ai_settings.groq_api_key.strip())
    overall_status = "healthy" if db_ok else "degraded"
    health_data = HealthData(
        status=overall_status,
        app_name=app_settings.app_name,
        version=app_settings.app_version,
        environment=app_settings.environment,
        database="ok" if db_ok else "unavailable",
        ai_configured=ai_configured,
    )
    if db_ok:
        payload = ApiResponse[HealthData](
            success=True,
            data=health_data,
            message="Application is healthy.",
            error=None,
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=payload.model_dump(mode="json"),
        )

    payload = ApiResponse[HealthData](
        success=False,
        data=health_data,
        message="Database dependency is unavailable.",
        error=ApiError(
            code="database_unavailable", detail="Database connectivity check failed."
        ),
    )
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content=payload.model_dump(mode="json"),
    )


@router.get("/health", response_model=ApiResponse[HealthData])
def root_health(
    app_settings: AppSettings = Depends(get_app_settings),
    ai_settings: Settings = Depends(get_ai_settings),
) -> JSONResponse:
    """Root health-check endpoint."""
    return _build_health_response(app_settings, ai_settings)


@router.get("/api/v1/health", response_model=ApiResponse[HealthData])
def api_v1_health(
    app_settings: AppSettings = Depends(get_app_settings),
    ai_settings: Settings = Depends(get_ai_settings),
) -> JSONResponse:
    """Versioned health-check endpoint."""
    return _build_health_response(app_settings, ai_settings)

"""Health-check endpoints for application and dual-SQLite dependency readiness."""

import os
import sqlite3
from pathlib import Path

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse

from api.schemas.common import ApiError, ApiResponse, HealthData
from app.config import AppSettings, get_app_settings
from app.dependencies import get_ai_settings
from config.settings import Settings

router = APIRouter(tags=["health"])


def _check_database(db_path: Path) -> bool:
    """Verify clinical SQLite DB exists and is readable without creating empty files."""
    return _check_clinical_database(db_path) == "ok"


def _check_clinical_database(db_path: Path) -> str:
    """Read-only readiness check for clinical SQLite DB without side effects."""
    if not db_path.is_file():
        return "unavailable"
    connection: sqlite3.Connection | None = None
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=1.0)
        row = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reports' LIMIT 1;"
        ).fetchone()
        return "ok" if row is not None else "unavailable"
    except Exception:
        return "unavailable"
    finally:
        if connection is not None:
            connection.close()


def _check_chat_database(chat_db_path: Path) -> str:
    """Read-only readiness check for ADK chat SQLite DB allowing lazy absence."""
    if not chat_db_path.exists():
        parent = chat_db_path.parent
        if parent.is_dir() and os.access(parent, os.W_OK | os.X_OK):
            return "uninitialized"
        return "unavailable"
    if not chat_db_path.is_file():
        return "unavailable"
    connection: sqlite3.Connection | None = None
    try:
        uri = f"{chat_db_path.resolve().as_uri()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=1.0)
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table';"
            ).fetchall()
        }
        return "ok" if {"sessions", "events"}.issubset(tables) else "unavailable"
    except Exception:
        return "unavailable"
    finally:
        if connection is not None:
            connection.close()


def _build_health_response(
    request: Request,
    app_settings: AppSettings,
    ai_settings: Settings,
) -> JSONResponse:
    db_path = Path(app_settings.database_path)
    chat_db_path = getattr(
        request.app.state,
        "chat_session_db_path",
        db_path.with_name("labbuddy_chat_sessions.db"),
    )
    clinical_status = _check_clinical_database(db_path)
    chat_status = _check_chat_database(Path(chat_db_path))
    ai_configured = bool(ai_settings.groq_api_key and ai_settings.groq_api_key.strip())
    healthy = clinical_status == "ok" and chat_status in {"ok", "uninitialized"}
    overall_status = "healthy" if healthy else "degraded"
    health_data = HealthData(
        status=overall_status,
        app_name=app_settings.app_name,
        version=app_settings.app_version,
        environment=app_settings.environment,
        database=clinical_status,
        chat_database=chat_status,
        ai_configured=ai_configured,
    )
    if healthy:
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

    failed_parts: list[str] = []
    if clinical_status != "ok":
        failed_parts.append("clinical database")
    if chat_status == "unavailable":
        failed_parts.append("chat session database")
    detail = (
        f"Readiness check failed for: {', '.join(failed_parts)}."
        if failed_parts
        else "Database connectivity check failed."
    )
    payload = ApiResponse[HealthData](
        success=False,
        data=health_data,
        message="Database dependency is unavailable.",
        error=ApiError(code="database_unavailable", detail=detail),
    )
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content=payload.model_dump(mode="json"),
    )


@router.get("/health", response_model=ApiResponse[HealthData])
def root_health(
    request: Request,
    app_settings: AppSettings = Depends(get_app_settings),
    ai_settings: Settings = Depends(get_ai_settings),
) -> JSONResponse:
    """Root health-check endpoint."""
    return _build_health_response(request, app_settings, ai_settings)


@router.get("/api/v1/health", response_model=ApiResponse[HealthData])
def api_v1_health(
    request: Request,
    app_settings: AppSettings = Depends(get_app_settings),
    ai_settings: Settings = Depends(get_ai_settings),
) -> JSONResponse:
    """Versioned health-check endpoint."""
    return _build_health_response(request, app_settings, ai_settings)

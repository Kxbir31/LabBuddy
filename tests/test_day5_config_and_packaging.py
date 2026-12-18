"""Day 5 tests for P1-1 (configuration loading) and P1-6 (dependency declarations)."""

import importlib
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from pydantic import ValidationError

from app.config import AppSettings
from app.dependencies import get_ai_settings
from app.main import create_app
from config.settings import (
    DEFAULT_DATABASE_PATH,
    DEFAULT_FALLBACK_MODEL_NAME,
    DEFAULT_MAX_PDF_SIZE_MB,
    DEFAULT_MODEL_NAME,
    Settings,
)
from database.repository import ReportRepository
from services.application.chat_service import LongitudinalChatService
from services.application.explanation_app_service import ExplanationAppService
from services.application.report_service import ReportAppService

ROOT = Path(__file__).resolve().parent.parent


def test_settings_loads_env_example_and_ignores_unrelated_app_keys() -> None:
    """P1-1: config.settings.Settings loads .env.example cleanly without extra_forbidden."""
    env_example = ROOT / ".env.example"
    settings = Settings(_env_file=env_example)
    assert settings.model_name == DEFAULT_MODEL_NAME
    assert settings.fallback_model_name == DEFAULT_FALLBACK_MODEL_NAME
    assert settings.max_pdf_size_mb == DEFAULT_MAX_PDF_SIZE_MB
    assert settings.database_path == DEFAULT_DATABASE_PATH
    assert settings.date_day_first is True
    assert settings.llm_request_timeout_seconds > 0
    assert settings.llm_max_retries >= 0


def test_settings_minimal_env_missing_optional_and_invalid_types(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Settings supports minimal envs, preserves defaults, and rejects invalid field types."""
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    minimal_env = tmp_path / "minimal.env"
    minimal_env.write_text("ENVIRONMENT=development\nUNRELATED_KEY=hello\n", encoding="utf-8")

    s_min = Settings(_env_file=minimal_env)
    assert s_min.groq_api_key is None
    assert s_min.model_name == DEFAULT_MODEL_NAME

    s_empty = Settings(_env_file=None)
    assert s_empty.groq_api_key is None
    assert s_empty.fallback_model_name == DEFAULT_FALLBACK_MODEL_NAME

    bad_env = tmp_path / "bad.env"
    bad_env.write_text("MAX_PDF_SIZE_MB=not_an_integer\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        Settings(_env_file=bad_env)

    with pytest.raises(ValidationError):
        Settings(_env_file=None, llm_max_retries="invalid-int")  # type: ignore[arg-type]


def test_production_app_settings_rejects_missing_secret_and_loads_valid_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AppSettings enforces production SECRET_KEY while coexisting with Settings on the same env."""
    monkeypatch.delenv("SECRET_KEY", raising=False)
    prod_bad = tmp_path / "prod_bad.env"
    prod_bad.write_text("ENVIRONMENT=production\nSECRET_KEY=short\n", encoding="utf-8")
    with pytest.raises(ValueError, match="SECRET_KEY"):
        AppSettings(_env_file=prod_bad)

    prod_good = tmp_path / "prod_good.env"
    prod_good.write_text(
        "ENVIRONMENT=production\n"
        "SECRET_KEY=0123456789abcdef0123456789abcdef0123456789\n"
        f"DATABASE_PATH={tmp_path / 'prod.db'}\n"
        "MODEL_NAME=groq/openai/gpt-oss-20b\n",
        encoding="utf-8",
    )
    app_cfg = AppSettings(_env_file=prod_good)
    ai_cfg = Settings(_env_file=prod_good)
    assert app_cfg.environment == "production"
    assert ai_cfg.model_name == "groq/openai/gpt-oss-20b"


def test_get_ai_settings_compatibility_with_application_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """get_ai_settings() integrates cleanly with Report, Explanation, and Chat services."""
    env_file = tmp_path / "service.env"
    env_file.write_text(
        (ROOT / ".env.example").read_text(encoding="utf-8"), encoding="utf-8"
    )
    ai_settings = Settings(_env_file=env_file)
    monkeypatch.setattr("app.dependencies.get_settings", lambda: ai_settings)

    resolved = get_ai_settings()
    repo = ReportRepository(tmp_path / "svc.db")
    session_svc = SqliteSessionService(str(tmp_path / "chat.db"))

    report_svc = ReportAppService(
        repository=repo, ai_settings=resolved, max_upload_size_mb=20
    )
    explanation_svc = ExplanationAppService(repository=repo, ai_settings=resolved)
    chat_svc = LongitudinalChatService(
        repository=repo, session_service=session_svc, ai_settings=resolved
    )
    assert report_svc.ai_settings.model_name == DEFAULT_MODEL_NAME
    assert explanation_svc.ai_settings.fallback_model_name == DEFAULT_FALLBACK_MODEL_NAME
    assert chat_svc.ai_settings.chat_turn_timeout_seconds == resolved.chat_turn_timeout_seconds


def test_requirements_files_and_app_import_lifespan(tmp_path: Path) -> None:
    """P1-6: Runtime & dev dependencies are explicitly pinned without stray CLI lines."""
    req_lines = [
        line.strip()
        for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    req_dev_lines = [
        line.strip()
        for line in (ROOT / "requirements-dev.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]

    pkg_pattern = re.compile(r"^[A-Za-z0-9_.-]+==[A-Za-z0-9_.+-]+$")
    for line in req_lines + req_dev_lines:
        assert pkg_pattern.match(line), f"Invalid dependency line: {line!r}"
        assert "uvicorn app.main" not in line

    req_names = [line.split("==", 1)[0].lower() for line in req_lines]
    assert len(req_names) == len(set(req_names)), "Duplicate packages in requirements.txt"
    for required in ("fastapi", "uvicorn", "google-adk", "litellm", "pdfplumber", "pydantic", "pydantic-settings", "python-dotenv"):
        assert required in req_names

    dev_names = [line.split("==", 1)[0].lower() for line in req_dev_lines]
    assert len(dev_names) == len(set(dev_names)), "Duplicate packages in requirements-dev.txt"
    assert "pytest" in dev_names and "reportlab" in dev_names

    assert importlib.import_module("fastapi") is not None
    assert importlib.import_module("uvicorn") is not None

    app = create_app(
        AppSettings(_env_file=None, database_path=str(tmp_path / "boot.db"), environment="test")
    )
    with TestClient(app) as client:
        resp = client.get("/api/v1/health")
        assert resp.status_code == 200
        assert resp.json()["data"]["status"] == "healthy"

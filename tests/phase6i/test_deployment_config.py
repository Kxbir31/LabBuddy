"""Task H: Deployment configuration, env loading, and static asset readiness tests."""

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import AppSettings
from app.main import create_app


def test_env_example_contains_no_real_secrets_and_documents_required_vars() -> None:
    """Verify .env.example uses placeholders only and includes app & AI keys."""
    root = Path(__file__).resolve().parents[2]
    env_example = (root / ".env.example").read_text(encoding="utf-8")
    assert "GROQ_API_KEY=your_groq_api_key_here" in env_example
    assert "gsk_" not in env_example
    for key in (
        "ENVIRONMENT=",
        "DATABASE_PATH=",
        "MAX_UPLOAD_SIZE_MB=",
        "SESSION_TTL_HOURS=",
        "LOG_LEVEL=",
        "SECRET_KEY=",
        "CORS_ORIGINS=",
    ):
        assert key in env_example
    assert (root / "docs" / "DEPLOYMENT.md").is_file()


def test_production_settings_and_database_initialization(
    tmp_path: Path, monkeypatch
) -> None:
    """AppSettings loads env overrides and create_app initializes DB & static assets."""
    db_file = tmp_path / "prod" / "labbuddy.db"
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("DATABASE_PATH", str(db_file))
    monkeypatch.setenv("MAX_UPLOAD_SIZE_MB", "10")
    monkeypatch.setenv("SESSION_TTL_HOURS", "12")
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    monkeypatch.setenv("SECRET_KEY", "a-very-long-random-production-secret-key-at-least-32-chars")

    settings = AppSettings(_env_file=None)
    assert settings.environment == "production"
    assert settings.max_upload_size_mb == 10
    assert settings.session_ttl_hours == 12
    assert settings.log_level == "WARNING"

    client = TestClient(create_app(settings))
    assert db_file.is_file()
    health = client.get("/api/v1/health")
    assert health.status_code == 200
    assert health.json()["data"]["environment"] == "production"

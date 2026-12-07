"""Phase 6A tests: application foundation, health checks, config, and exception handling."""

from pathlib import Path

from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.config import AppSettings
from app.exceptions import ResourceNotFoundError
from app.main import create_app


def _make_client(tmp_path: Path) -> TestClient:
    settings = AppSettings(
        database_path=str(tmp_path / "app.db"),
        environment="test",
        secret_key="test-app-secret-not-for-prod",
    )
    app = create_app(settings)
    return TestClient(app, raise_server_exceptions=False)


def test_health_endpoints_return_ok_without_exposing_secrets(tmp_path: Path) -> None:
    """Both /health and /api/v1/health report healthy database and omit secrets."""
    client = _make_client(tmp_path)
    for path in ("/health", "/api/v1/health"):
        resp = client.get(path)
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["error"] is None
        assert body["data"]["status"] == "healthy"
        assert body["data"]["database"] == "ok"
        assert body["data"]["environment"] == "test"
        assert "secret_key" not in body["data"]
        assert "groq_api_key" not in body["data"]
        assert "X-Request-Id" in resp.headers


def test_exception_handlers_return_structured_api_response_without_tracebacks(
    tmp_path: Path,
) -> None:
    """AppError, validation errors, and unexpected errors return structured JSON."""
    settings = AppSettings(database_path=str(tmp_path / "err.db"), environment="test")
    app = create_app(settings)

    class Item(BaseModel):
        count: int

    @app.get("/_test/not-found")
    def _not_found() -> None:
        raise ResourceNotFoundError("Missing item.")

    @app.post("/_test/validate")
    def _validate(item: Item) -> dict[str, int]:
        return {"count": item.count}

    @app.get("/_test/boom")
    def _boom() -> None:
        raise RuntimeError("sensitive internal trace details")

    client = TestClient(app, raise_server_exceptions=False)

    r1 = client.get("/_test/not-found")
    assert r1.status_code == 404
    assert r1.json()["success"] is False
    assert r1.json()["error"]["code"] == "not_found"

    r2 = client.post("/_test/validate", json={"count": "not-an-int"})
    assert r2.status_code == 422
    assert r2.json()["success"] is False
    assert r2.json()["error"]["code"] == "validation_error"

    r3 = client.get("/_test/boom")
    assert r3.status_code == 500
    body3 = r3.json()
    assert body3["success"] is False
    assert body3["error"]["code"] == "internal_error"
    assert "Traceback" not in str(body3)
    assert "sensitive internal trace details" not in str(body3)


def test_frontend_index_and_static_assets_served(tmp_path: Path) -> None:
    """Frontend index.html and static CSS/JS are served without exposing secrets."""
    client = _make_client(tmp_path)
    idx = client.get("/")
    assert idx.status_code == 200
    assert "LabBuddy" in idx.text
    assert "GROQ_API_KEY" not in idx.text

    css = client.get("/static/styles.css")
    assert css.status_code == 200
    js = client.get("/static/app.js")
    assert js.status_code == 200
    assert "groq_api_key" not in js.text

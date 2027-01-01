"""FastAPI application entry point and factory for LabBuddy."""

from contextlib import asynccontextmanager
import hashlib
import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from agents.adk_sessions import FencedSqliteSessionService

from api.routes.analytics import router as analytics_router
from api.routes.auth import router as auth_router
from api.routes.chat import router as chat_router
from api.routes.explanations import router as explanations_router
from api.routes.health import router as health_router
from api.routes.reports import router as reports_router
from api.routes.user import router as user_router
from app.config import AppSettings, get_app_settings
from app.exceptions import register_exception_handlers
from app.middleware import RequestLoggingMiddleware
from database.repository import ReportRepository
from services.application.auth_service import AuthRateLimiter
from services.application.reset_orchestrator import ResetOrchestrator


def _configure_logging(level_name: str) -> None:
    """Configure structured root logging once."""
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


def create_app(app_settings: AppSettings | None = None) -> FastAPI:
    """Create and configure the LabBuddy FastAPI application."""
    settings = app_settings or get_app_settings()
    settings.validate_secret_configuration()
    _configure_logging(settings.log_level)

    # Ensure database schema exists once at application construction and share state.
    repository = ReportRepository(Path(settings.database_path))
    chat_session_db = Path(settings.database_path).with_name("labbuddy_chat_sessions.db")
    chat_session_db.parent.mkdir(parents=True, exist_ok=True)
    chat_session_service = FencedSqliteSessionService(
        db_path=str(chat_session_db),
        clinical_verifier=repository.verify_completion_authorization,
        activation_verifier=repository.verify_activation_authorization,
    )
    reset_orchestrator = ResetOrchestrator(
        repository=repository,
        session_service=chat_session_service,
        chat_db_path=chat_session_db,
        drain_timeout_seconds=settings.reset_drain_timeout_seconds,
        lease_seconds=settings.reset_lease_seconds,
    )

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        if settings.enable_startup_reset_recovery:
            await reset_orchestrator.recover_incomplete_operations()
        yield
        await chat_session_service.close()

    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        docs_url="/api/docs",
        redoc_url="/api/redoc",
        lifespan=_lifespan,
    )
    app.state.repository = repository
    app.state.chat_session_db_path = chat_session_db
    app.state.chat_session_service = chat_session_service
    app.state.reset_orchestrator = reset_orchestrator
    app.state.auth_rate_limiter = AuthRateLimiter(
        max_attempts=settings.auth_rate_limit_max_attempts,
        window_seconds=settings.auth_rate_limit_window_seconds,
    )
    app.dependency_overrides[get_app_settings] = lambda: settings

    app.add_middleware(RequestLoggingMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    register_exception_handlers(app)

    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(reports_router)
    app.include_router(explanations_router)
    app.include_router(analytics_router)
    app.include_router(user_router)
    app.include_router(chat_router)

    static_dir = Path(__file__).resolve().parent / "static"
    if static_dir.is_dir():
        class NoCacheStaticFiles(StaticFiles):
            """Serve static bundles with revalidation so unhashed app.js/styles.css never go stale."""

            async def get_response(self, path: str, scope: object) -> object:
                response = await super().get_response(path, scope)
                if path in ("app.js", "styles.css", "index.html"):
                    response.headers["Cache-Control"] = "no-cache, must-revalidate"
                return response

        app.mount("/static", NoCacheStaticFiles(directory=str(static_dir)), name="static")

        @app.get("/", include_in_schema=False)
        def serve_index() -> HTMLResponse:
            html = (static_dir / "index.html").read_text(encoding="utf-8")
            js_path = static_dir / "app.js"
            css_path = static_dir / "styles.css"
            if js_path.exists():
                js_ver = hashlib.sha256(js_path.read_bytes()).hexdigest()[:10]
                html = html.replace('"/static/app.js"', f'"/static/app.js?v={js_ver}"')
            if css_path.exists():
                css_ver = hashlib.sha256(css_path.read_bytes()).hexdigest()[:10]
                html = html.replace('"/static/styles.css"', f'"/static/styles.css?v={css_ver}"')
            return HTMLResponse(
                content=html,
                headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
            )

    return app


class _LazyASGIApp:
    """Defer default create_app() until ASGI execution so importing app.main performs no DB I/O."""

    def __init__(self) -> None:
        self._instance: FastAPI | None = None

    def _get_app(self) -> FastAPI:
        if self._instance is None:
            self._instance = create_app()
        return self._instance

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        await self._get_app()(scope, receive, send)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._get_app(), name)


app = _LazyASGIApp()

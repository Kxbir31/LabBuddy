"""FastAPI dependency injection providers for settings, repository, and services."""

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from google.adk.sessions import BaseSessionService

from app.config import AppSettings, get_app_settings
from app.exceptions import AuthenticationError
from config.settings import Settings, get_settings
from database.models import StoredUser
from database.repository import ReportRepository
from services.application.analytics_service import AnalyticsService
from services.application.auth_service import AuthRateLimiter, AuthService
from services.application.chat_service import LongitudinalChatService
from services.application.explanation_app_service import ExplanationAppService
from services.application.report_service import ReportAppService
from services.application.reset_journal_service import ResetJournalService

_bearer_scheme = HTTPBearer(auto_error=False)


def get_ai_settings() -> Settings:
    """Provide AI/extraction Settings instance."""
    return get_settings()


def get_repository(request: Request) -> ReportRepository:
    """Provide the startup-initialized ReportRepository from app.state."""
    return request.app.state.repository


def get_chat_session_service(request: Request) -> BaseSessionService:
    """Provide the startup-initialized persistent ADK session service."""
    return request.app.state.chat_session_service


def get_auth_service(
    request: Request,
    repository: ReportRepository = Depends(get_repository),
    app_settings: AppSettings = Depends(get_app_settings),
) -> AuthService:
    """Provide AuthService configured with session TTL, chat store, and reset orchestrator."""
    chat_session_service = getattr(request.app.state, "chat_session_service", None)
    reset_orchestrator = getattr(request.app.state, "reset_orchestrator", None)
    return AuthService(
        repository,
        session_ttl_hours=app_settings.session_ttl_hours,
        session_service=chat_session_service,
        reset_orchestrator=reset_orchestrator,
    )


def get_auth_rate_limiter(request: Request) -> AuthRateLimiter:
    """Provide app-scoped AuthRateLimiter stored on app.state."""
    return request.app.state.auth_rate_limiter


def get_current_token(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> str:
    """Extract bearer token from Authorization header."""
    if (
        credentials is None
        or credentials.scheme.lower() != "bearer"
        or not credentials.credentials
    ):
        raise AuthenticationError("Authentication credentials were not provided.")
    return credentials.credentials


def get_current_user(
    token: str = Depends(get_current_token),
    auth_service: AuthService = Depends(get_auth_service),
) -> StoredUser:
    """Resolve authenticated user from the verified bearer session token."""
    return auth_service.authenticate_token(token)


def get_report_app_service(
    repository: ReportRepository = Depends(get_repository),
    ai_settings: Settings = Depends(get_ai_settings),
    app_settings: AppSettings = Depends(get_app_settings),
) -> ReportAppService:
    """Provide ReportAppService configured with repository, upload limits, and permit TTL."""
    return ReportAppService(
        repository=repository,
        ai_settings=ai_settings,
        max_upload_size_mb=app_settings.max_upload_size_mb,
        permit_ttl_seconds=app_settings.mutation_permit_ttl_seconds,
    )


def get_reset_journal_service(
    repository: ReportRepository = Depends(get_repository),
) -> ResetJournalService:
    """Provide ResetJournalService for durable reset-operation status tracking."""
    return ResetJournalService(repository=repository)


def get_explanation_app_service(
    repository: ReportRepository = Depends(get_repository),
    ai_settings: Settings = Depends(get_ai_settings),
    app_settings: AppSettings = Depends(get_app_settings),
) -> ExplanationAppService:
    """Provide ExplanationAppService wrapping Phase 5 explanation generation."""
    return ExplanationAppService(
        repository=repository,
        ai_settings=ai_settings,
        permit_ttl_seconds=app_settings.mutation_permit_ttl_seconds,
    )


def get_analytics_service(
    repository: ReportRepository = Depends(get_repository),
) -> AnalyticsService:
    """Provide AnalyticsService for dashboard and longitudinal analytics."""
    return AnalyticsService(repository=repository)


def get_chat_service(
    repository: ReportRepository = Depends(get_repository),
    session_service: BaseSessionService = Depends(get_chat_session_service),
    ai_settings: Settings = Depends(get_ai_settings),
    app_settings: AppSettings = Depends(get_app_settings),
) -> LongitudinalChatService:
    """Provide LongitudinalChatService for conversational longitudinal Q&A."""
    return LongitudinalChatService(
        repository=repository,
        session_service=session_service,
        ai_settings=ai_settings,
        permit_ttl_seconds=app_settings.mutation_permit_ttl_seconds,
    )

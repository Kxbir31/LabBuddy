"""Centralized application exceptions and FastAPI error handlers."""

import logging

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from api.schemas.common import ApiError, ApiResponse

logger = logging.getLogger(__name__)


class AppError(Exception):
    """Base application-layer error mapped to a structured HTTP response."""

    status_code: int = status.HTTP_400_BAD_REQUEST
    error_code: str = "app_error"

    def __init__(self, message: str, *, error_code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if error_code is not None:
            self.error_code = error_code


class AuthenticationError(AppError):
    """Raised when credentials or session tokens are missing or invalid."""

    status_code = status.HTTP_401_UNAUTHORIZED
    error_code = "authentication_failed"


class AuthorizationError(AppError):
    """Raised when an authenticated user lacks permission for an action."""

    status_code = status.HTTP_403_FORBIDDEN
    error_code = "forbidden"


class ResourceNotFoundError(AppError):
    """Raised when a requested resource does not exist or is not owned by the caller."""

    status_code = status.HTTP_404_NOT_FOUND
    error_code = "not_found"


class ValidationAppError(AppError):
    """Raised when application-level input validation fails."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    error_code = "validation_error"


class ConflictError(AppError):
    """Raised on duplicate registration or duplicate report upload."""

    status_code = status.HTTP_409_CONFLICT
    error_code = "conflict"


class PayloadTooLargeError(AppError):
    """Raised when an uploaded file exceeds configured size limits."""

    status_code = status.HTTP_413_CONTENT_TOO_LARGE
    error_code = "payload_too_large"


class ProcessingError(AppError):
    """Raised when PDF ingestion or explanation processing fails recoverably."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    error_code = "processing_error"


class RateLimitError(AppError):
    """Raised when an endpoint exceeds allowed request rate."""

    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    error_code = "rate_limit_exceeded"


class StorageOperationError(AppError):
    """Raised when a persistent storage operation fails recoverably."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    error_code = "storage_operation_failed"


def register_exception_handlers(app: FastAPI) -> None:
    """Attach centralized JSON exception handlers without exposing stack traces."""

    @app.exception_handler(AppError)
    async def handle_app_error(_request: Request, exc: AppError) -> JSONResponse:
        payload = ApiResponse[None](
            success=False,
            data=None,
            message=exc.message,
            error=ApiError(code=exc.error_code, detail=exc.message),
        )
        return JSONResponse(
            status_code=exc.status_code, content=payload.model_dump(mode="json")
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        errors = [
            f"{'.'.join(str(part) for part in err.get('loc', ()))}: {err.get('msg', 'Invalid value')}"
            for err in exc.errors()
        ]
        summary = "; ".join(errors) if errors else "Request validation failed."
        payload = ApiResponse[None](
            success=False,
            data=None,
            message="Invalid request data.",
            error=ApiError(code="validation_error", detail=summary),
        )
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=payload.model_dump(mode="json"),
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        _request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        detail = str(exc.detail) if exc.detail else "Request failed."
        payload = ApiResponse[None](
            success=False,
            data=None,
            message=detail,
            error=ApiError(code=f"http_{exc.status_code}", detail=detail),
        )
        return JSONResponse(
            status_code=exc.status_code, content=payload.model_dump(mode="json")
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(
        _request: Request, exc: Exception
    ) -> JSONResponse:
        logger.exception("Unhandled application error: %s", type(exc).__name__)
        payload = ApiResponse[None](
            success=False,
            data=None,
            message="An internal error occurred.",
            error=ApiError(
                code="internal_error",
                detail="An unexpected error occurred while processing the request.",
            ),
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=payload.model_dump(mode="json"),
        )

"""Centralized application exceptions and FastAPI error handlers."""

import logging
import math
import sqlite3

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
    retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        error_code: str | None = None,
        retryable: bool | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if error_code is not None:
            self.error_code = error_code
        if retryable is not None:
            self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds


class AuthenticationError(AppError):
    """Raised when credentials or session tokens are missing or invalid."""

    status_code = status.HTTP_401_UNAUTHORIZED
    error_code = "authentication_failed"
    retryable = False


class AuthorizationError(AppError):
    """Raised when an authenticated user lacks permission for an action."""

    status_code = status.HTTP_403_FORBIDDEN
    error_code = "forbidden"
    retryable = False


class ResourceNotFoundError(AppError):
    """Raised when a requested resource does not exist or is not owned by the caller."""

    status_code = status.HTTP_404_NOT_FOUND
    error_code = "not_found"
    retryable = False


class ValidationAppError(AppError):
    """Raised when application-level input validation fails."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    error_code = "validation_error"
    retryable = False


class ConflictError(AppError):
    """Raised on duplicate registration, duplicate upload, or stale session conflict."""

    status_code = status.HTTP_409_CONFLICT
    error_code = "conflict"
    retryable = False


class PayloadTooLargeError(AppError):
    """Raised when an uploaded file exceeds configured size limits."""

    status_code = status.HTTP_413_CONTENT_TOO_LARGE
    error_code = "payload_too_large"
    retryable = False


class ProcessingError(AppError):
    """Raised when PDF ingestion or explanation processing fails recoverably."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    error_code = "processing_error"
    retryable = False


class RateLimitError(AppError):
    """Raised when an endpoint exceeds allowed request rate."""

    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    error_code = "rate_limit_exceeded"
    retryable = True


class StorageOperationError(AppError):
    """Raised when a persistent storage operation fails recoverably."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    error_code = "storage_operation_failed"
    retryable = True


class StorageUnavailableError(StorageOperationError):
    """Raised when storage is temporarily unavailable (I/O, disk, or open failure)."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    error_code = "STORAGE_UNAVAILABLE"
    retryable = True


class StorageBusyError(StorageUnavailableError):
    """Raised when SQLite is temporarily busy or locked."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    error_code = "STORAGE_BUSY"
    retryable = True


class StorageCorruptionError(AppError):
    """Raised when SQLite reports database corruption or an invalid database file."""

    status_code = status.HTTP_500_INTERNAL_SERVER_ERROR
    error_code = "STORAGE_CORRUPTION"
    retryable = False


class ProviderError(ProcessingError):
    """Base error for upstream AI provider failures mapped to non-422 statuses."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    error_code = "PROVIDER_UNAVAILABLE"
    retryable = True


class ProviderTimeoutError(ProviderError):
    """Raised when an upstream AI provider call times out."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    error_code = "PROVIDER_TIMEOUT"
    retryable = True


class ProviderUnavailableError(ProviderError):
    """Raised when the upstream AI provider is unreachable or returns 5xx."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    error_code = "PROVIDER_UNAVAILABLE"
    retryable = True


class ProviderRateLimitError(ProviderError):
    """Raised when the upstream AI provider throttles requests (HTTP 429)."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    error_code = "PROVIDER_RATE_LIMITED"
    retryable = True


class ProviderConfigurationError(ProviderError):
    """Raised when server-side AI credentials or permissions are misconfigured."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    error_code = "PROVIDER_MISCONFIGURED"
    retryable = False


class ProviderBadRequestError(ProviderError):
    """Raised when the upstream AI provider rejects the model request as invalid."""

    status_code = status.HTTP_502_BAD_GATEWAY
    error_code = "PROVIDER_REQUEST_FAILED"
    retryable = False


def classify_sqlite_error(exc: sqlite3.Error) -> AppError | None:
    """Classify SQLite exceptions without treating programming errors as retryable.

    Returns a structured AppError for busy/locked, temporary I/O/disk/open failures,
    and corruption. Returns None for programming/schema errors so they map to a safe
    generic 500 internal error with full internal diagnostics.
    """
    if isinstance(exc, (sqlite3.ProgrammingError, sqlite3.InterfaceError)):
        return None

    msg = str(exc).lower()
    err_name = str(getattr(exc, "sqlite_errorname", "") or "").upper()

    if (
        "locked" in msg
        or "busy" in msg
        or err_name.startswith("SQLITE_BUSY")
        or err_name.startswith("SQLITE_LOCKED")
    ):
        return StorageBusyError("Your data is temporarily busy. Please try again.")

    if (
        "malformed" in msg
        or "corrupt" in msg
        or "not a database" in msg
        or err_name.startswith("SQLITE_CORRUPT")
        or err_name.startswith("SQLITE_NOTADB")
    ):
        return StorageCorruptionError(
            "A storage integrity error occurred. Please contact support."
        )

    if isinstance(exc, sqlite3.OperationalError) and (
        "disk i/o" in msg
        or "i/o error" in msg
        or "disk is full" in msg
        or "no space" in msg
        or "unable to open" in msg
        or "can't open" in msg
        or "readonly" in msg
        or "read-only" in msg
        or err_name.startswith("SQLITE_IOERR")
        or err_name.startswith("SQLITE_FULL")
        or err_name.startswith("SQLITE_CANTOPEN")
        or err_name.startswith("SQLITE_READONLY")
    ):
        return StorageUnavailableError(
            "Your data is temporarily unavailable. Please try again."
        )

    return None


def _build_app_error_response(exc: AppError) -> JSONResponse:
    headers: dict[str, str] = {}
    if exc.retry_after_seconds is not None and exc.retry_after_seconds >= 0:
        header_val = max(1, math.ceil(exc.retry_after_seconds)) if exc.retry_after_seconds > 0 else 0
        headers["Retry-After"] = str(header_val)
    payload = ApiResponse[None](
        success=False,
        data=None,
        message=exc.message,
        error=ApiError(
            code=exc.error_code,
            detail=exc.message,
            message=exc.message,
            retryable=exc.retryable,
            retry_after_seconds=exc.retry_after_seconds,
        ),
    )
    return JSONResponse(
        status_code=exc.status_code,
        content=payload.model_dump(mode="json"),
        headers=headers or None,
    )


def _build_internal_error_response() -> JSONResponse:
    payload = ApiResponse[None](
        success=False,
        data=None,
        message="An internal error occurred.",
        error=ApiError(
            code="internal_error",
            detail="An unexpected error occurred while processing the request.",
            message="An internal error occurred.",
            retryable=False,
        ),
    )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content=payload.model_dump(mode="json"),
    )


def register_exception_handlers(app: FastAPI) -> None:
    """Attach centralized JSON exception handlers without exposing stack traces."""

    @app.exception_handler(AppError)
    async def handle_app_error(_request: Request, exc: AppError) -> JSONResponse:
        return _build_app_error_response(exc)

    @app.exception_handler(sqlite3.Error)
    async def handle_sqlite_error(_request: Request, exc: sqlite3.Error) -> JSONResponse:
        classified = classify_sqlite_error(exc)
        err_name = getattr(exc, "sqlite_errorname", None) or type(exc).__name__
        if classified is not None:
            if isinstance(classified, StorageCorruptionError):
                logger.error(
                    "Storage corruption detected: category=%s sqlite_error=%s",
                    classified.error_code,
                    err_name,
                    exc_info=exc,
                )
            else:
                logger.warning(
                    "Transient storage error: category=%s sqlite_error=%s",
                    classified.error_code,
                    err_name,
                )
            return _build_app_error_response(classified)
        logger.exception("Unhandled SQLite error: %s", err_name)
        return _build_internal_error_response()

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
            error=ApiError(
                code="validation_error",
                detail=summary,
                message="Invalid request data.",
                retryable=False,
            ),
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
            error=ApiError(
                code=f"http_{exc.status_code}",
                detail=detail,
                message=detail,
                retryable=exc.status_code in {429, 503},
            ),
        )
        return JSONResponse(
            status_code=exc.status_code, content=payload.model_dump(mode="json")
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(
        _request: Request, exc: Exception
    ) -> JSONResponse:
        logger.exception("Unhandled application error: %s", type(exc).__name__)
        return _build_internal_error_response()

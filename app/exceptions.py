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


def sanitize_retry_after_seconds(value: float | int | None) -> float | None:
    """Return a finite non-negative float or None so NaN/Inf never leak into JSON/headers."""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    if not math.isfinite(fval):
        return None
    return max(0.0, fval)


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
        operation_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if error_code is not None:
            self.error_code = error_code
        if retryable is not None:
            self.retryable = retryable
        self.retry_after_seconds = sanitize_retry_after_seconds(retry_after_seconds)
        self.operation_id = operation_id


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


class MutationBlockedByResetError(ConflictError):
    """Raised when user mutations are closed because a workspace reset is active."""

    status_code = status.HTTP_409_CONFLICT
    error_code = "MUTATION_BLOCKED_BY_RESET"
    retryable = True


class StaleMutationPermitError(ConflictError):
    """Raised when an operation's mutation permit expired or was invalidated by reset."""

    status_code = status.HTTP_409_CONFLICT
    error_code = "STALE_MUTATION_PERMIT"
    retryable = True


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
    """Raised when a LabBuddy client exceeds application-level request limits (HTTP 429).

    Distinct from upstream dependency throttling (ProviderRateLimitError, HTTP 503):
    here the caller itself exceeded LabBuddy's configured quota.
    Note: error_code remains 'rate_limit_exceeded' to preserve existing API contract
    verified by tests/phase6i/test_auth_security.py.
    """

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
    """Raised when an upstream AI provider throttles LabBuddy (HTTP 503, retryable).

    Returns 503 rather than 429 because the LabBuddy client has not exceeded its own
    quota; an upstream dependency is temporarily throttling requests.
    """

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


_SQLITE_BUSY_PRIMARY_CODES = frozenset({sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})
_SQLITE_CORRUPT_PRIMARY_CODES = frozenset({sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB})
_SQLITE_UNAVAILABLE_PRIMARY_CODES = frozenset(
    {
        sqlite3.SQLITE_IOERR,
        sqlite3.SQLITE_FULL,
        sqlite3.SQLITE_CANTOPEN,
        sqlite3.SQLITE_READONLY,
    }
)


def classify_sqlite_error(exc: sqlite3.Error) -> AppError | None:
    """Classify SQLite exceptions preferring sqlite_errorcode and sqlite_errorname.

    Primary/extended SQLite result codes are matched first (via `code & 0xFF`).
    Message matching is used only when neither code nor errorname metadata is set.
    Integrity, programming, and interface errors return None so conflict handlers
    and the generic 500 handler remain intact.
    """
    if isinstance(
        exc, (sqlite3.ProgrammingError, sqlite3.InterfaceError, sqlite3.IntegrityError)
    ):
        return None

    err_code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(err_code, int) and not isinstance(err_code, bool):
        primary = err_code & 0xFF
        if primary in _SQLITE_BUSY_PRIMARY_CODES:
            return StorageBusyError("Your data is temporarily busy. Please try again.")
        if primary in _SQLITE_CORRUPT_PRIMARY_CODES:
            return StorageCorruptionError(
                "A storage integrity error occurred. Please contact support."
            )
        if primary in _SQLITE_UNAVAILABLE_PRIMARY_CODES:
            return StorageUnavailableError(
                "Your data is temporarily unavailable. Please try again."
            )
        return None

    err_name = getattr(exc, "sqlite_errorname", None)
    if isinstance(err_name, str) and err_name.strip():
        upper_name = err_name.strip().upper()
        if upper_name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")):
            return StorageBusyError("Your data is temporarily busy. Please try again.")
        if upper_name.startswith(("SQLITE_CORRUPT", "SQLITE_NOTADB")):
            return StorageCorruptionError(
                "A storage integrity error occurred. Please contact support."
            )
        if upper_name.startswith(
            ("SQLITE_IOERR", "SQLITE_FULL", "SQLITE_CANTOPEN", "SQLITE_READONLY")
        ):
            return StorageUnavailableError(
                "Your data is temporarily unavailable. Please try again."
            )
        return None

    # Fallback only when neither numeric code nor errorname metadata is available.
    msg = str(exc).lower()
    if "locked" in msg or "busy" in msg:
        return StorageBusyError("Your data is temporarily busy. Please try again.")

    if "malformed" in msg or "corrupt" in msg or "not a database" in msg:
        return StorageCorruptionError(
            "A storage integrity error occurred. Please contact support."
        )

    if isinstance(exc, sqlite3.OperationalError) and any(
        token in msg
        for token in (
            "disk i/o",
            "i/o error",
            "disk is full",
            "no space",
            "unable to open",
            "can't open",
            "readonly",
            "read-only",
        )
    ):
        return StorageUnavailableError(
            "Your data is temporarily unavailable. Please try again."
        )

    return None


def _build_app_error_response(exc: AppError) -> JSONResponse:
    headers: dict[str, str] = {}
    safe_retry_after = sanitize_retry_after_seconds(exc.retry_after_seconds)
    if safe_retry_after is not None:
        header_val = math.ceil(safe_retry_after) if safe_retry_after > 0 else 0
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
            retry_after_seconds=safe_retry_after,
            operation_id=exc.operation_id,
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

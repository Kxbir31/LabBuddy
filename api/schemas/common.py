"""Shared API response envelope, pagination, and health schemas."""

from typing import Generic, TypeVar

from pydantic import BaseModel, ConfigDict

T = TypeVar("T")


class ApiError(BaseModel):
    """Structured error payload returned on failed API requests."""

    model_config = ConfigDict(extra="forbid")

    code: str
    detail: str
    message: str | None = None
    retryable: bool = False
    retry_after_seconds: float | None = None
    operation_id: str | None = None


class ApiResponse(BaseModel, Generic[T]):
    """Consistent JSON response envelope across all LabBuddy API endpoints."""

    model_config = ConfigDict(extra="forbid")

    success: bool
    data: T | None = None
    message: str | None = None
    error: ApiError | None = None


class PaginationMeta(BaseModel):
    """Pagination metadata for list endpoints."""

    model_config = ConfigDict(extra="forbid")

    page: int
    page_size: int
    total: int
    total_pages: int


class HealthData(BaseModel):
    """Dependency and application health information without sensitive details."""

    model_config = ConfigDict(extra="forbid")

    status: str
    app_name: str
    version: str
    environment: str
    database: str
    chat_database: str = "uninitialized"
    ai_configured: bool

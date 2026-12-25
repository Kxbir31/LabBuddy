"""Shared SQLite-backed mutation permit acquisition, verification, and error mapping."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager

from app.exceptions import (
    AppError,
    MutationBlockedByResetError,
    StaleMutationPermitError,
)
from database.models import MutationPermit
from database.repository import ReportRepository
from services.errors import (
    MutationBlockedByResetDomainError,
    StaleMutationPermitDomainError,
)

logger = logging.getLogger(__name__)


def map_permit_domain_error(exc: BaseException) -> AppError | None:
    """Convert domain permit/gate exceptions into safe HTTP 409 AppError responses."""
    if isinstance(exc, MutationBlockedByResetDomainError):
        return MutationBlockedByResetError(str(exc))
    if isinstance(exc, StaleMutationPermitDomainError):
        return StaleMutationPermitError(str(exc))
    return None


@contextmanager
def sync_mutation_permit(
    repository: ReportRepository,
    user_id: str,
    operation_name: str,
    *,
    worker_id: str = "api-worker",
    ttl_seconds: float = 60.0,
) -> Iterator[MutationPermit]:
    """Acquire an in-flight SQLite mutation permit and release it on exit."""
    try:
        permit = repository.acquire_mutation_permit(
            user_id=user_id,
            operation_name=operation_name,
            worker_id=worker_id,
            ttl_seconds=ttl_seconds,
        )
    except (MutationBlockedByResetDomainError, StaleMutationPermitDomainError) as exc:
        mapped = map_permit_domain_error(exc)
        assert mapped is not None
        raise mapped from exc

    try:
        yield permit
    finally:
        try:
            repository.release_mutation_permit(permit)
        except Exception as release_exc:
            logger.warning(
                "Failed to release sync mutation permit (%s): %s",
                operation_name,
                type(release_exc).__name__,
            )


@asynccontextmanager
async def async_mutation_permit(
    repository: ReportRepository,
    user_id: str,
    operation_name: str,
    *,
    worker_id: str = "api-worker",
    ttl_seconds: float = 60.0,
) -> AsyncIterator[MutationPermit]:
    """Acquire an in-flight SQLite mutation permit for async flows and always release."""
    try:
        permit = await asyncio.to_thread(
            repository.acquire_mutation_permit,
            user_id=user_id,
            operation_name=operation_name,
            worker_id=worker_id,
            ttl_seconds=ttl_seconds,
        )
    except (MutationBlockedByResetDomainError, StaleMutationPermitDomainError) as exc:
        mapped = map_permit_domain_error(exc)
        assert mapped is not None
        raise mapped from exc

    try:
        yield permit
    finally:
        try:
            await asyncio.shield(asyncio.to_thread(repository.release_mutation_permit, permit))
        except asyncio.CancelledError:
            try:
                repository.release_mutation_permit(permit)
            except Exception as cancel_rel_exc:
                logger.warning(
                    "Failed to release async mutation permit on cancel (%s): %s",
                    operation_name,
                    type(cancel_rel_exc).__name__,
                )
        except Exception as release_exc:
            logger.warning(
                "Failed to release async mutation permit (%s): %s",
                operation_name,
                type(release_exc).__name__,
            )

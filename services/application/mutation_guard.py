"""Shared SQLite-backed mutation permit acquisition, heartbeat, and error mapping."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager

from agents.adk_sessions import bind_chat_writer_permit
from agents.chat_fence import ChatFenceStore
from app.exceptions import (
    AppError,
    ConflictError,
    MutationBlockedByResetError,
    StaleMutationPermitError,
)
from database.models import ChatWritePermit, MutationPermit
from database.repository import ReportRepository
from services.errors import (
    MutationBlockedByResetDomainError,
    StaleMutationPermitDomainError,
    StaleResetClaimDomainError,
)

logger = logging.getLogger(__name__)


def map_permit_domain_error(exc: BaseException) -> AppError | None:
    """Convert domain permit/gate/claim exceptions into safe HTTP 409 AppError responses."""
    if isinstance(exc, MutationBlockedByResetDomainError):
        return MutationBlockedByResetError(str(exc))
    if isinstance(exc, StaleMutationPermitDomainError):
        return StaleMutationPermitError(str(exc))
    if isinstance(exc, StaleResetClaimDomainError):
        return ConflictError(
            str(exc),
            error_code="STALE_RESET_CLAIM",
            retryable=True,
        )
    return None


def _compute_heartbeat_interval(
    ttl_seconds: float, explicit_interval: float | None
) -> float:
    if explicit_interval is not None:
        return max(0.01, explicit_interval)
    return max(0.02, min(max(0.05, ttl_seconds) * 0.35, 5.0))


async def _stop_heartbeat_task(task: asyncio.Task[None] | None) -> None:
    if task is None:
        return
    if not task.done():
        task.cancel()
    try:
        await asyncio.shield(asyncio.gather(task, return_exceptions=True))
    except (asyncio.CancelledError, Exception):
        pass


def _release_sync_quietly(fn: Callable[[], None], label: str) -> None:
    try:
        fn()
    except Exception as exc:
        logger.warning("Failed to release %s: %s", label, type(exc).__name__)


async def _release_async_quietly(fn: Callable[[], None], label: str) -> None:
    try:
        await asyncio.shield(asyncio.to_thread(fn))
    except asyncio.CancelledError:
        _release_sync_quietly(fn, f"{label} on cancel")
    except Exception as exc:
        logger.warning("Failed to release %s: %s", label, type(exc).__name__)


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
        _release_sync_quietly(
            lambda: repository.release_mutation_permit(permit),
            f"sync mutation permit ({operation_name})",
        )


@asynccontextmanager
async def async_mutation_permit(
    repository: ReportRepository,
    user_id: str,
    operation_name: str,
    *,
    worker_id: str = "api-worker",
    ttl_seconds: float = 60.0,
    heartbeat_interval_seconds: float | None = None,
    enable_heartbeat: bool = True,
) -> AsyncIterator[MutationPermit]:
    """Acquire an in-flight clinical permit, maintain heartbeat, and always release."""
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

    interval = _compute_heartbeat_interval(ttl_seconds, heartbeat_interval_seconds)

    async def _heartbeat_loop() -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await asyncio.to_thread(
                    repository.heartbeat_mutation_permit,
                    permit,
                    ttl_seconds=ttl_seconds,
                )
            except (
                MutationBlockedByResetDomainError,
                StaleMutationPermitDomainError,
            ):
                return
            except asyncio.CancelledError:
                raise
            except Exception as hb_exc:
                logger.warning(
                    "Clinical permit heartbeat transient failure (%s): %s",
                    operation_name,
                    type(hb_exc).__name__,
                )
                return

    hb_task = asyncio.create_task(_heartbeat_loop()) if enable_heartbeat else None
    try:
        yield permit
    finally:
        await _stop_heartbeat_task(hb_task)
        await _release_async_quietly(
            lambda: repository.release_mutation_permit(permit),
            f"async mutation permit ({operation_name})",
        )


@asynccontextmanager
async def async_dual_mutation_permit(
    repository: ReportRepository,
    chat_fence_store: ChatFenceStore | None,
    user_id: str,
    operation_name: str,
    *,
    worker_id: str = "api-worker",
    ttl_seconds: float = 60.0,
    heartbeat_interval_seconds: float | None = None,
    enable_heartbeat: bool = True,
) -> AsyncIterator[tuple[MutationPermit, ChatWritePermit | None]]:
    """Acquire clinical + chat permits atomically in each store, heartbeat both, and bind context."""
    try:
        clinical_permit = await asyncio.to_thread(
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

    chat_permit: ChatWritePermit | None = None
    if chat_fence_store is not None:
        try:
            chat_permit = await asyncio.to_thread(
                chat_fence_store.acquire_write_permit,
                user_id=user_id,
                operation_name=operation_name,
                worker_id=worker_id,
                ttl_seconds=ttl_seconds,
            )
        except (MutationBlockedByResetDomainError, StaleMutationPermitDomainError) as exc:
            await _release_async_quietly(
                lambda: repository.release_mutation_permit(clinical_permit),
                f"clinical permit after chat gate rejection ({operation_name})",
            )
            mapped = map_permit_domain_error(exc)
            assert mapped is not None
            raise mapped from exc
        except BaseException:
            await _release_async_quietly(
                lambda: repository.release_mutation_permit(clinical_permit),
                f"clinical permit after chat acquire failure ({operation_name})",
            )
            raise

    interval = _compute_heartbeat_interval(ttl_seconds, heartbeat_interval_seconds)

    async def _heartbeat_loop() -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await asyncio.to_thread(
                    repository.heartbeat_mutation_permit,
                    clinical_permit,
                    ttl_seconds=ttl_seconds,
                )
                if chat_fence_store is not None and chat_permit is not None:
                    await asyncio.to_thread(
                        chat_fence_store.heartbeat_write_permit,
                        chat_permit,
                        ttl_seconds=ttl_seconds,
                    )
            except (
                MutationBlockedByResetDomainError,
                StaleMutationPermitDomainError,
            ):
                return
            except asyncio.CancelledError:
                raise
            except Exception as hb_exc:
                logger.warning(
                    "Dual permit heartbeat transient failure (%s): %s",
                    operation_name,
                    type(hb_exc).__name__,
                )
                return

    hb_task = asyncio.create_task(_heartbeat_loop()) if enable_heartbeat else None
    try:
        with bind_chat_writer_permit(chat_permit):
            yield clinical_permit, chat_permit
    finally:
        await _stop_heartbeat_task(hb_task)
        if chat_fence_store is not None and chat_permit is not None:
            cp = chat_permit
            await _release_async_quietly(
                lambda: chat_fence_store.release_write_permit(cp),
                f"chat write permit ({operation_name})",
            )
        await _release_async_quietly(
            lambda: repository.release_mutation_permit(clinical_permit),
            f"clinical mutation permit ({operation_name})",
        )

"""Recoverable dual-database user-data reset orchestrator and startup recovery."""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from google.adk.sessions import BaseSessionService

from agents.adk_sessions import SanitizedSessionService
from agents.longitudinal_chat_agent import CHAT_APP_NAME
from api.schemas.auth import UserDataResetData
from app.exceptions import (
    AppError,
    StorageCorruptionError,
    StorageOperationError,
    classify_sqlite_error,
)
from database.models import (
    ResetOperationPhase,
    ResetOperationRecord,
    ResetOperationStatus,
)
from database.repository import ReportRepository
from services.application.reset_journal_service import ResetJournalService
from services.errors import ResetOperationNotFoundError

logger = logging.getLogger(__name__)

MAX_CHAT_DELETE_PASSES = 100
DEFAULT_DRAIN_POLL_SECONDS = 0.05


def _unwrap_session_service(
    session_service: BaseSessionService,
) -> BaseSessionService:
    cur: Any = session_service
    seen: set[int] = set()
    while hasattr(cur, "inner") and id(cur) not in seen:
        seen.add(id(cur))
        cur = cur.inner
    return cur


class ResetOrchestrator:
    """Coordinates durable journaling, mutation gates, draining, dual-DB reset, and recovery."""

    def __init__(
        self,
        *,
        repository: ReportRepository,
        session_service: BaseSessionService | None,
        chat_db_path: Path | None = None,
        drain_timeout_seconds: float = 5.0,
        drain_poll_seconds: float = DEFAULT_DRAIN_POLL_SECONDS,
        lease_seconds: float = 30.0,
        worker_id: str | None = None,
    ) -> None:
        self.repository = repository
        self.journal = ResetJournalService(repository)
        self.session_service = session_service
        self.chat_db_path = chat_db_path
        self.drain_timeout_seconds = max(0.0, drain_timeout_seconds)
        self.drain_poll_seconds = max(0.01, drain_poll_seconds)
        self.lease_seconds = max(0.2, lease_seconds)
        self.worker_id = worker_id or f"worker-{os.getpid()}-{uuid.uuid4().hex[:8]}"

    def _resolve_chat_db_path(self) -> Path | None:
        if self.chat_db_path is not None:
            return self.chat_db_path
        if self.session_service is None:
            return None
        raw_inner = _unwrap_session_service(self.session_service)
        raw_path = getattr(raw_inner, "_db_path", None)
        if isinstance(raw_path, str) and raw_path and raw_path != ":memory:":
            return Path(raw_path)
        return None

    async def _list_user_chat_sessions(
        self, user_id: str, page_token: str | None = None
    ) -> tuple[list[Any], str | None]:
        assert self.session_service is not None
        if page_token is not None:
            try:
                resp = await self.session_service.list_sessions(
                    app_name=CHAT_APP_NAME,
                    user_id=user_id,
                    page_token=page_token,  # type: ignore[call-arg]
                )
            except TypeError:
                resp = await self.session_service.list_sessions(
                    app_name=CHAT_APP_NAME, user_id=user_id
                )
        else:
            resp = await self.session_service.list_sessions(
                app_name=CHAT_APP_NAME, user_id=user_id
            )
        sessions = list(getattr(resp, "sessions", None) or [])
        next_token = getattr(resp, "next_page_token", None)
        return sessions, next_token if isinstance(next_token, str) and next_token else None

    async def _verify_adk_chat_empty(
        self, user_id: str, deleted_session_ids: set[str]
    ) -> None:
        if self.session_service is None:
            return
        sessions, _ = await self._list_user_chat_sessions(user_id)
        if sessions:
            raise RuntimeError("Chat sessions remained after deletion.")
        for sid in deleted_session_ids:
            existing = await self.session_service.get_session(
                app_name=CHAT_APP_NAME, user_id=user_id, session_id=sid
            )
            if existing is not None:
                raise RuntimeError("Deleted chat session still readable after deletion.")

        chat_db = self._resolve_chat_db_path()
        if chat_db is not None and chat_db.is_file():
            resolved = chat_db.resolve()
            conn = sqlite3.connect(f"file:{resolved}?mode=ro", uri=True, timeout=5.0)
            try:
                tables = {
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table';"
                    ).fetchall()
                }
                if "sessions" in tables:
                    sess_cnt = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM sessions WHERE app_name = ? AND user_id = ?;",
                            (CHAT_APP_NAME, user_id),
                        ).fetchone()[0]
                    )
                    if sess_cnt > 0:
                        raise RuntimeError("Chat session rows remained in SQLite store.")
                if "events" in tables:
                    evt_cnt = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM events WHERE app_name = ? AND user_id = ?;",
                            (CHAT_APP_NAME, user_id),
                        ).fetchone()[0]
                    )
                    if evt_cnt > 0:
                        raise RuntimeError("Chat event rows remained in SQLite store.")
            finally:
                conn.close()

    async def _delete_and_verify_adk_chat(self, user_id: str) -> None:
        if self.session_service is None:
            return
        deleted_session_ids: set[str] = set()
        for _ in range(MAX_CHAT_DELETE_PASSES):
            deleted_any_in_pass = False
            page_token: str | None = None
            for _page in range(MAX_CHAT_DELETE_PASSES):
                sessions, next_token = await self._list_user_chat_sessions(
                    user_id, page_token=page_token
                )
                for sess in sessions:
                    deleted_session_ids.add(sess.id)
                    deleted_any_in_pass = True
                    await self.session_service.delete_session(
                        app_name=CHAT_APP_NAME,
                        user_id=user_id,
                        session_id=sess.id,
                    )
                if next_token is None:
                    break
                page_token = next_token
            if not deleted_any_in_pass:
                break
        await self._verify_adk_chat_empty(user_id, deleted_session_ids)

    async def _drain_active_permits(
        self,
        user_id: str,
        operation_id: str,
        *,
        drain_timeout_seconds: float,
    ) -> bool:
        """Wait up to drain_timeout_seconds for active healthy permits to finish or expire."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, drain_timeout_seconds)
        while True:
            active_count = await asyncio.to_thread(
                self.repository.count_active_mutation_permits, user_id
            )
            if active_count == 0:
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.to_thread(
                self.repository.claim_reset_operation,
                user_id,
                operation_id,
                worker_id=self.worker_id,
                lease_seconds=self.lease_seconds,
            )
            await asyncio.sleep(self.drain_poll_seconds)

    def _map_stage_failure(
        self,
        exc: Exception,
        *,
        user_id: str,
        operation_id: str,
        default_failure_code: str,
        default_http_code: str,
        default_message: str,
    ) -> AppError:
        failure_code = default_failure_code
        classified: AppError | None = None
        for candidate in (exc, getattr(exc, "__cause__", None)):
            if isinstance(candidate, sqlite3.Error):
                classified = classify_sqlite_error(candidate)
                if classified is not None:
                    failure_code = classified.error_code
                    break
        try:
            self.journal.record_failure(user_id, operation_id, failure_code)
        except Exception as rec_exc:
            logger.warning(
                "Failed to record reset failure for op=%s: %s",
                operation_id,
                type(rec_exc).__name__,
            )
        if classified is not None:
            return type(classified)(
                classified.message,
                error_code=classified.error_code,
                retryable=classified.retryable,
                operation_id=operation_id,
            )
        return StorageOperationError(
            default_message,
            error_code=default_http_code,
            retryable=True,
            operation_id=operation_id,
        )

    async def _run_claimed_operation(
        self,
        record: ResetOperationRecord,
        *,
        keep_token_hash: str | None,
        drain_timeout_seconds: float,
    ) -> UserDataResetData:
        user_id = record.user_id
        operation_id = record.operation_id
        current = record
        try:
            await asyncio.to_thread(
                self.repository.close_mutation_gate, user_id, operation_id
            )
            drained = await self._drain_active_permits(
                user_id,
                operation_id,
                drain_timeout_seconds=drain_timeout_seconds,
            )
            if not drained:
                latest = self.journal.get_operation(user_id, operation_id)
                return UserDataResetData(
                    operation_id=operation_id,
                    status=latest.status.value,
                    phase=latest.phase.value,
                    reset_completed=False,
                    account_retained=True,
                    other_sessions_revoked=False,
                )

            current = self.journal.get_operation(user_id, operation_id)
            if current.status == ResetOperationStatus.COMPLETED:
                return UserDataResetData(
                    operation_id=operation_id,
                    status="COMPLETED",
                    phase="COMPLETED",
                    reset_completed=True,
                    account_retained=True,
                    other_sessions_revoked=True,
                )

            if current.phase in {
                ResetOperationPhase.REQUESTED,
                ResetOperationPhase.CHAT_DELETE,
            }:
                current = self.journal.transition_operation(
                    user_id,
                    operation_id,
                    ResetOperationStatus.CHAT_DELETE_PENDING,
                )
                try:
                    await self._delete_and_verify_adk_chat(user_id)
                except Exception as exc:
                    logger.error(
                        "Chat session deletion failed during reset (user_id=%s op=%s): %s",
                        user_id,
                        operation_id,
                        type(exc).__name__,
                    )
                    raise self._map_stage_failure(
                        exc,
                        user_id=user_id,
                        operation_id=operation_id,
                        default_failure_code="CHAT_DELETION_FAILED",
                        default_http_code="chat_deletion_failed",
                        default_message=(
                            "Unable to delete conversation history right now. "
                            "Clinical data was not modified; please try again."
                        ),
                    ) from exc

                current = self.journal.transition_operation(
                    user_id,
                    operation_id,
                    ResetOperationStatus.CLINICAL_DELETE_PENDING,
                )

            if current.phase == ResetOperationPhase.CLINICAL_DELETE:
                if current.status == ResetOperationStatus.RECOVERY_REQUIRED:
                    current = self.journal.transition_operation(
                        user_id,
                        operation_id,
                        ResetOperationStatus.CLINICAL_DELETE_PENDING,
                    )
                await asyncio.to_thread(
                    self.repository.claim_reset_operation,
                    user_id,
                    operation_id,
                    worker_id=self.worker_id,
                    lease_seconds=self.lease_seconds,
                )
                try:
                    await self._verify_adk_chat_empty(user_id, set())
                except Exception as exc:
                    logger.error(
                        "Chat emptiness verification failed on clinical phase (user_id=%s op=%s): %s",
                        user_id,
                        operation_id,
                        type(exc).__name__,
                    )
                    raise self._map_stage_failure(
                        exc,
                        user_id=user_id,
                        operation_id=operation_id,
                        default_failure_code="CHAT_DELETION_FAILED",
                        default_http_code="chat_deletion_failed",
                        default_message=(
                            "Unable to verify conversation history deletion right now. "
                            "Clinical data was not modified; please try again."
                        ),
                    ) from exc

                try:
                    await asyncio.to_thread(
                        self.repository.delete_all_user_data,
                        user_id,
                        keep_token_hash=keep_token_hash,
                        operation_id=operation_id,
                    )
                except Exception as exc:
                    logger.error(
                        "Clinical data deletion failed during reset (user_id=%s op=%s): %s",
                        user_id,
                        operation_id,
                        type(exc).__name__,
                    )
                    raise self._map_stage_failure(
                        exc,
                        user_id=user_id,
                        operation_id=operation_id,
                        default_failure_code="CLINICAL_DELETION_FAILED",
                        default_http_code="clinical_deletion_failed",
                        default_message=(
                            "Conversation history was deleted, but clinical data deletion failed. Please retry."
                        ),
                    ) from exc

            return UserDataResetData(
                operation_id=operation_id,
                status=ResetOperationStatus.COMPLETED.value,
                phase=ResetOperationPhase.COMPLETED.value,
                reset_completed=True,
                account_retained=True,
                other_sessions_revoked=True,
            )
        finally:
            try:
                await asyncio.to_thread(
                    self.repository.release_reset_operation_claim,
                    user_id,
                    operation_id,
                    worker_id=self.worker_id,
                )
            except Exception as rel_exc:
                logger.warning(
                    "Failed to release reset worker claim op=%s: %s",
                    operation_id,
                    type(rel_exc).__name__,
                )

    async def execute_reset(
        self,
        *,
        user_id: str,
        keep_token_hash: str | None = None,
        idempotency_key: str | None = None,
        drain_timeout_seconds: float | None = None,
    ) -> UserDataResetData:
        """Start or idempotently resume a durable user-data reset operation."""
        if idempotency_key is not None:
            record, _created = await asyncio.to_thread(
                self.journal.create_or_get_operation, user_id, idempotency_key
            )
        else:
            existing = await asyncio.to_thread(
                self.journal.get_active_operation, user_id
            )
            if existing is not None:
                record = existing
            else:
                record, _created = await asyncio.to_thread(
                    self.journal.create_or_get_operation,
                    user_id,
                    f"reset-{uuid.uuid4()}",
                )

        if record.status == ResetOperationStatus.COMPLETED:
            return UserDataResetData(
                operation_id=record.operation_id,
                status="COMPLETED",
                phase="COMPLETED",
                reset_completed=True,
                account_retained=True,
                other_sessions_revoked=True,
            )

        claimed_rec, claimed = await asyncio.to_thread(
            self.repository.claim_reset_operation,
            user_id,
            record.operation_id,
            worker_id=self.worker_id,
            lease_seconds=self.lease_seconds,
        )
        if claimed_rec.status == ResetOperationStatus.COMPLETED:
            return UserDataResetData(
                operation_id=claimed_rec.operation_id,
                status="COMPLETED",
                phase="COMPLETED",
                reset_completed=True,
                account_retained=True,
                other_sessions_revoked=True,
            )
        if not claimed:
            return UserDataResetData(
                operation_id=claimed_rec.operation_id,
                status=claimed_rec.status.value,
                phase=claimed_rec.phase.value,
                reset_completed=False,
                account_retained=True,
                other_sessions_revoked=False,
            )

        return await self._run_claimed_operation(
            claimed_rec,
            keep_token_hash=keep_token_hash,
            drain_timeout_seconds=(
                self.drain_timeout_seconds
                if drain_timeout_seconds is None
                else drain_timeout_seconds
            ),
        )

    async def retry_operation(
        self,
        *,
        user_id: str,
        operation_id: str,
        keep_token_hash: str | None = None,
        drain_timeout_seconds: float | None = None,
    ) -> UserDataResetData:
        """Resume an owned incomplete reset operation forward from its persisted phase."""
        record = await asyncio.to_thread(
            self.journal.get_operation, user_id, operation_id
        )
        if record.status == ResetOperationStatus.COMPLETED:
            return UserDataResetData(
                operation_id=record.operation_id,
                status="COMPLETED",
                phase="COMPLETED",
                reset_completed=True,
                account_retained=True,
                other_sessions_revoked=True,
            )

        claimed_rec, claimed = await asyncio.to_thread(
            self.repository.claim_reset_operation,
            user_id,
            record.operation_id,
            worker_id=self.worker_id,
            lease_seconds=self.lease_seconds,
        )
        if not claimed:
            return UserDataResetData(
                operation_id=claimed_rec.operation_id,
                status=claimed_rec.status.value,
                phase=claimed_rec.phase.value,
                reset_completed=False,
                account_retained=True,
                other_sessions_revoked=False,
            )

        return await self._run_claimed_operation(
            claimed_rec,
            keep_token_hash=keep_token_hash,
            drain_timeout_seconds=(
                self.drain_timeout_seconds
                if drain_timeout_seconds is None
                else drain_timeout_seconds
            ),
        )

    async def recover_incomplete_operations(
        self, *, drain_timeout_seconds: float = 0.25
    ) -> list[str]:
        """Claim and recover any non-COMPLETED reset operations safely on worker startup."""
        incomplete = await asyncio.to_thread(
            self.repository.list_incomplete_reset_operations
        )
        recovered_ids: list[str] = []
        for op in incomplete:
            try:
                claimed_rec, claimed = await asyncio.to_thread(
                    self.repository.claim_reset_operation,
                    op.user_id,
                    op.operation_id,
                    worker_id=self.worker_id,
                    lease_seconds=self.lease_seconds,
                )
            except ResetOperationNotFoundError:
                continue
            if not claimed or claimed_rec.status == ResetOperationStatus.COMPLETED:
                continue
            try:
                res = await self._run_claimed_operation(
                    claimed_rec,
                    keep_token_hash=None,
                    drain_timeout_seconds=drain_timeout_seconds,
                )
                if res.reset_completed:
                    recovered_ids.append(op.operation_id)
            except StorageCorruptionError:
                logger.error(
                    "Startup reset recovery halted on corruption for op=%s.",
                    op.operation_id,
                )
            except AppError as exc:
                logger.warning(
                    "Startup reset recovery deferred op=%s: code=%s",
                    op.operation_id,
                    exc.error_code,
                )
            except Exception as exc:
                logger.warning(
                    "Startup reset recovery failed op=%s: %s",
                    op.operation_id,
                    type(exc).__name__,
                )
        return recovered_ids

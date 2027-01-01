"""Recoverable dual-database user-data reset orchestrator with 4-stage handoff."""

from __future__ import annotations

import asyncio
import datetime
import logging
import os
import sqlite3
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from google.adk.sessions import BaseSessionService
from google.adk.sessions.sqlite_session_service import SqliteSessionService

from agents.adk_sessions import (
    FencedSqliteSessionService,
    bind_chat_reset_claim,
)
from agents.chat_fence import ChatFenceStore
from agents.longitudinal_chat_agent import CHAT_APP_NAME
from api.schemas.auth import UserDataResetData
from app.exceptions import (
    AppError,
    StorageCorruptionError,
    StorageOperationError,
    classify_sqlite_error,
)
from database.models import (
    ResetActivationAuthorization,
    ResetChatFenceClaim,
    ResetCompletionAuthorization,
    ResetOperationPhase,
    ResetOperationRecord,
    ResetOperationStatus,
    ResetWorkerClaim,
)
from database.repository import ReportRepository
from services.application.reset_journal_service import ResetJournalService
from services.errors import ResetOperationNotFoundError, StaleResetClaimDomainError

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
    """Coordinates durable journaling, 4-stage ownership handoff, dual-DB reset, and recovery."""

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
        clock: Callable[[], datetime.datetime] | None = None,
    ) -> None:
        self.repository = repository
        self.journal = ResetJournalService(repository)
        self._clock = clock or (lambda: datetime.datetime.now(datetime.timezone.utc))
        if (
            session_service is not None
            and type(session_service) is SqliteSessionService
            and getattr(session_service, "_db_path", "") not in ("", ":memory:")
        ):
            session_service = FencedSqliteSessionService(
                db_path=str(session_service._db_path),
                clinical_verifier=repository.verify_completion_authorization,
                activation_verifier=repository.verify_activation_authorization,
            )
        self.session_service = session_service
        self.chat_db_path = chat_db_path
        self.drain_timeout_seconds = max(0.0, drain_timeout_seconds)
        self.drain_poll_seconds = max(0.01, drain_poll_seconds)
        self.lease_seconds = max(0.2, lease_seconds)
        self.worker_id = worker_id or f"worker-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.chat_fence_store = self._build_chat_fence_store()
        if self.chat_fence_store is not None:
            self.chat_fence_store.set_clinical_verifier(
                self.repository.verify_completion_authorization
            )
            self.chat_fence_store.set_activation_verifier(
                self.repository.verify_activation_authorization
            )

    def _build_chat_fence_store(self) -> ChatFenceStore | None:
        if self.session_service is not None:
            raw = _unwrap_session_service(self.session_service)
            if isinstance(raw, FencedSqliteSessionService) and raw.fence_store is not None:
                return raw.fence_store
        resolved = self._resolve_chat_db_path()
        return (
            ChatFenceStore(
                resolved,
                clock=self._clock,
                clinical_verifier=self.repository.verify_completion_authorization,
                activation_verifier=self.repository.verify_activation_authorization,
            )
            if resolved is not None
            else None
        )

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

    @staticmethod
    def _format_utc_ms(dt: datetime.datetime) -> str:
        utc_dt = dt.astimezone(datetime.timezone.utc)
        return f"{utc_dt:%Y-%m-%dT%H:%M:%S}.{utc_dt.microsecond // 1000:03d}+00:00"

    @classmethod
    def _make_claim(cls, record: ResetOperationRecord) -> ResetWorkerClaim:
        if (
            record.worker_id is None
            or record.claim_generation < 1
            or record.lease_expires_at is None
        ):
            raise StaleResetClaimDomainError(
                "Reset operation record lacks an active claim generation or lease expiry."
            )
        return ResetWorkerClaim(
            operation_id=record.operation_id,
            user_id=record.user_id,
            worker_id=record.worker_id,
            claim_generation=record.claim_generation,
            lease_expires_at=cls._format_utc_ms(record.lease_expires_at),
        )

    def _acquire_ownership_handoff(
        self, user_id: str, operation_id: str
    ) -> tuple[ResetWorkerClaim | None, ResetChatFenceClaim | None, ResetOperationRecord]:
        """Execute Stage A -> Stage B -> Stage C -> Stage D ownership handoff."""
        # Stage A: Reserve takeover in clinical DB (immediately invalidates any prior owner).
        reserved_rec, reserved = self.repository.reserve_reset_takeover(
            user_id,
            operation_id,
            worker_id=self.worker_id,
            lease_seconds=self.lease_seconds,
        )
        if reserved_rec.status == ResetOperationStatus.COMPLETED or not reserved:
            return None, None, reserved_rec

        reserved_gen = reserved_rec.claim_generation
        revoked_rfg = 0

        # Stage B: Irreversibly revoke previous chat ownership (does NOT activate new worker).
        if self.chat_fence_store is not None:
            _chat_gen, revoked_rfg = self.chat_fence_store.revoke_chat_reset_ownership(
                user_id,
                operation_id=operation_id,
                reserved_generation=reserved_gen,
                pending_worker_id=self.worker_id,
            )

        # Stage C: Activate new clinical owner only after successful chat-side revocation.
        activated_rec = self.repository.activate_reset_takeover(
            user_id,
            operation_id,
            worker_id=self.worker_id,
            claim_generation=reserved_gen,
            lease_seconds=self.lease_seconds,
        )
        claim = self._make_claim(activated_rec)

        # Stage D: Activate new chat owner only after clinical activation and verification.
        activation_auth = self.repository.make_activation_authorization(activated_rec)
        chat_claim: ResetChatFenceClaim | None = None
        if self.chat_fence_store is not None:
            chat_claim = self.chat_fence_store.activate_chat_reset_ownership(
                user_id,
                operation_id=operation_id,
                claim_generation=claim.claim_generation,
                worker_id=claim.worker_id,
                expected_reset_fence_generation=revoked_rfg,
                lease_expires_at=claim.lease_expires_at,
                activation_auth=activation_auth,
                activation_verifier=self.repository.verify_activation_authorization,
            )

        return claim, chat_claim, activated_rec

    def _renew_clinical_claim(self, claim: ResetWorkerClaim) -> ResetWorkerClaim:
        renewed_record = self.repository.renew_reset_claim(
            claim, lease_seconds=self.lease_seconds
        )
        return self._make_claim(renewed_record)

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
                if "user_states" in tables:
                    state_cnt = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM user_states WHERE app_name = ? AND user_id = ?;",
                            (CHAT_APP_NAME, user_id),
                        ).fetchone()[0]
                    )
                    if state_cnt > 0:
                        raise RuntimeError("Chat user_states rows remained in SQLite store.")
            finally:
                conn.close()

    async def _delete_and_verify_adk_chat(
        self,
        user_id: str,
        *,
        claim: ResetWorkerClaim,
        chat_claim: ResetChatFenceClaim | None,
    ) -> ResetWorkerClaim:
        if self.session_service is None:
            return claim
        deleted_session_ids: set[str] = set()
        raw_ss = _unwrap_session_service(self.session_service)
        cur_claim = claim

        for _ in range(MAX_CHAT_DELETE_PASSES):
            cur_claim = await asyncio.to_thread(self._renew_clinical_claim, cur_claim)
            deleted_any_in_pass = False
            page_token: str | None = None
            for _page in range(MAX_CHAT_DELETE_PASSES):
                cur_claim = await asyncio.to_thread(self._renew_clinical_claim, cur_claim)
                sessions, next_token = await self._list_user_chat_sessions(
                    user_id, page_token=page_token
                )
                for sess in sessions:
                    cur_claim = await asyncio.to_thread(self._renew_clinical_claim, cur_claim)
                    deleted_session_ids.add(sess.id)
                    deleted_any_in_pass = True
                    with bind_chat_reset_claim(chat_claim):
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

        if isinstance(raw_ss, FencedSqliteSessionService):
            cur_claim = await asyncio.to_thread(self._renew_clinical_claim, cur_claim)
            with bind_chat_reset_claim(chat_claim):
                await raw_ss.delete_user_states_for_reset(
                    app_name=CHAT_APP_NAME, user_id=user_id
                )

        await self._verify_adk_chat_empty(user_id, deleted_session_ids)
        return cur_claim

    async def _count_total_active_permits(self, user_id: str) -> int:
        clinical_count = await asyncio.to_thread(
            self.repository.count_active_mutation_permits, user_id
        )
        chat_count = 0
        if self.chat_fence_store is not None:
            chat_count = await asyncio.to_thread(
                self.chat_fence_store.count_active_write_permits, user_id
            )
        return clinical_count + chat_count

    async def _drain_active_permits(
        self,
        claim: ResetWorkerClaim,
        *,
        drain_timeout_seconds: float,
    ) -> tuple[bool, ResetWorkerClaim]:
        """Wait up to drain_timeout_seconds for active healthy permits to finish or expire."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, drain_timeout_seconds)
        cur_claim = claim
        while True:
            active_count = await self._count_total_active_permits(cur_claim.user_id)
            if active_count == 0:
                return True, cur_claim
            if loop.time() >= deadline:
                return False, cur_claim
            cur_claim = await asyncio.to_thread(self._renew_clinical_claim, cur_claim)
            await asyncio.sleep(self.drain_poll_seconds)

    def _map_stage_failure(
        self,
        exc: Exception,
        *,
        claim: ResetWorkerClaim,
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
            self.journal.record_failure(
                claim.user_id, claim.operation_id, failure_code, claim=claim
            )
        except StaleResetClaimDomainError:
            raise
        except Exception as rec_exc:
            logger.warning(
                "Failed to record reset failure for op=%s: %s",
                claim.operation_id,
                type(rec_exc).__name__,
            )
        if classified is not None:
            return type(classified)(
                classified.message,
                error_code=classified.error_code,
                retryable=classified.retryable,
                operation_id=claim.operation_id,
            )
        return StorageOperationError(
            default_message,
            error_code=default_http_code,
            retryable=True,
            operation_id=claim.operation_id,
        )

    def _reopen_chat_gate_with_auth(
        self,
        *,
        completion_auth: ResetCompletionAuthorization | None,
        chat_claim: ResetChatFenceClaim | None,
    ) -> None:
        if self.chat_fence_store is None or completion_auth is None:
            return
        self.chat_fence_store.reopen_gate_after_reset(
            completion_auth,
            chat_generation=(
                chat_claim.chat_generation if chat_claim is not None else None
            ),
            reset_fence_generation=(
                chat_claim.reset_fence_generation
                if chat_claim is not None
                else None
            ),
            clinical_verifier=self.repository.verify_completion_authorization,
        )
        if self.chat_fence_store.is_gate_closed(completion_auth.user_id):
            raise RuntimeError("Chat gate remained closed after reopening attempt.")

    def _are_both_gates_open(self, user_id: str) -> bool:
        if self.repository.is_mutation_gate_closed(user_id):
            return False
        if self.chat_fence_store is not None and self.chat_fence_store.is_gate_closed(user_id):
            return False
        return True

    async def _verify_or_reconcile_completed_operation(
        self, user_id: str, operation_id: str
    ) -> UserDataResetData:
        """Verify both gates are open for a COMPLETED operation; reconcile chat gate if needed."""
        if (
            self.chat_fence_store is not None
            and await asyncio.to_thread(self.chat_fence_store.is_gate_closed, user_id)
        ):
            comp_auth = await asyncio.to_thread(
                self.repository.get_completion_authorization, user_id, operation_id
            )
            if comp_auth is None:
                raise StorageOperationError(
                    "Unable to verify reset completion gate authorization right now. Please retry.",
                    error_code="chat_gate_reopen_failed",
                    retryable=True,
                    operation_id=operation_id,
                )
            try:
                await asyncio.to_thread(
                    self.chat_fence_store.reconcile_completed_gate,
                    comp_auth,
                    clinical_verifier=self.repository.verify_completion_authorization,
                )
            except StaleResetClaimDomainError as exc:
                raise StorageOperationError(
                    "Unable to reopen conversation access after reset. Please retry.",
                    error_code="CHAT_GATE_REOPEN_FAILED",
                    retryable=True,
                    operation_id=operation_id,
                ) from exc
            except sqlite3.Error as exc:
                classified = classify_sqlite_error(exc)
                if classified is not None:
                    raise type(classified)(
                        classified.message,
                        error_code=classified.error_code,
                        retryable=classified.retryable,
                        operation_id=operation_id,
                    ) from exc
                raise StorageOperationError(
                    "Unable to reopen conversation access after reset. Please retry.",
                    error_code="CHAT_GATE_REOPEN_FAILED",
                    retryable=True,
                    operation_id=operation_id,
                ) from exc
            except Exception as exc:
                raise StorageOperationError(
                    "Unable to reopen conversation access after reset. Please retry.",
                    error_code="CHAT_GATE_REOPEN_FAILED",
                    retryable=True,
                    operation_id=operation_id,
                ) from exc

        both_open = await asyncio.to_thread(self._are_both_gates_open, user_id)
        if not both_open:
            latest = await asyncio.to_thread(
                self.journal.get_operation, user_id, operation_id
            )
            return UserDataResetData(
                operation_id=operation_id,
                status=latest.status.value,
                phase=latest.phase.value,
                reset_completed=False,
                account_retained=True,
                other_sessions_revoked=False,
            )

        return UserDataResetData(
            operation_id=operation_id,
            status=ResetOperationStatus.COMPLETED.value,
            phase=ResetOperationPhase.COMPLETED.value,
            reset_completed=True,
            account_retained=True,
            other_sessions_revoked=True,
        )

    async def _run_claimed_operation(
        self,
        claim: ResetWorkerClaim,
        chat_claim: ResetChatFenceClaim | None,
        *,
        keep_token_hash: str | None,
        drain_timeout_seconds: float,
    ) -> UserDataResetData:
        user_id = claim.user_id
        operation_id = claim.operation_id
        try:
            await asyncio.to_thread(
                self.repository.close_mutation_gate,
                user_id,
                operation_id,
                claim=claim,
            )

            drained, claim = await self._drain_active_permits(
                claim,
                drain_timeout_seconds=drain_timeout_seconds,
            )
            if not drained:
                latest = await asyncio.to_thread(
                    self.journal.get_operation, user_id, operation_id
                )
                return UserDataResetData(
                    operation_id=operation_id,
                    status=latest.status.value,
                    phase=latest.phase.value,
                    reset_completed=False,
                    account_retained=True,
                    other_sessions_revoked=False,
                )

            current = await asyncio.to_thread(
                self.journal.get_operation, user_id, operation_id
            )
            if current.status == ResetOperationStatus.COMPLETED:
                return await self._verify_or_reconcile_completed_operation(
                    user_id, operation_id
                )

            if current.phase in {
                ResetOperationPhase.REQUESTED,
                ResetOperationPhase.CHAT_DELETE,
            }:
                current = await asyncio.to_thread(
                    self.journal.transition_operation,
                    user_id,
                    operation_id,
                    ResetOperationStatus.CHAT_DELETE_PENDING,
                    claim=claim,
                )
                try:
                    claim = await self._delete_and_verify_adk_chat(
                        user_id, claim=claim, chat_claim=chat_claim
                    )
                except StaleResetClaimDomainError:
                    raise
                except Exception as exc:
                    logger.error(
                        "Chat session deletion failed during reset (user_id=%s op=%s): %s",
                        user_id,
                        operation_id,
                        type(exc).__name__,
                    )
                    raise self._map_stage_failure(
                        exc,
                        claim=claim,
                        default_failure_code="CHAT_DELETION_FAILED",
                        default_http_code="chat_deletion_failed",
                        default_message=(
                            "Unable to delete conversation history right now. "
                            "Clinical data was not modified; please try again."
                        ),
                    ) from exc

                current = await asyncio.to_thread(
                    self.journal.transition_operation,
                    user_id,
                    operation_id,
                    ResetOperationStatus.CLINICAL_DELETE_PENDING,
                    claim=claim,
                )

            if current.phase == ResetOperationPhase.CLINICAL_DELETE:
                if current.status == ResetOperationStatus.RECOVERY_REQUIRED:
                    current = await asyncio.to_thread(
                        self.journal.transition_operation,
                        user_id,
                        operation_id,
                        ResetOperationStatus.CLINICAL_DELETE_PENDING,
                        claim=claim,
                    )
                claim = await asyncio.to_thread(self._renew_clinical_claim, claim)
                try:
                    await self._verify_adk_chat_empty(user_id, set())
                except StaleResetClaimDomainError:
                    raise
                except Exception as exc:
                    logger.error(
                        "Chat emptiness verification failed on clinical phase (user_id=%s op=%s): %s",
                        user_id,
                        operation_id,
                        type(exc).__name__,
                    )
                    raise self._map_stage_failure(
                        exc,
                        claim=claim,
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
                        claim=claim,
                        finalize=False,
                    )
                except StaleResetClaimDomainError:
                    raise
                except Exception as exc:
                    logger.error(
                        "Clinical data deletion failed during reset (user_id=%s op=%s): %s",
                        user_id,
                        operation_id,
                        type(exc).__name__,
                    )
                    raise self._map_stage_failure(
                        exc,
                        claim=claim,
                        default_failure_code="CLINICAL_DELETION_FAILED",
                        default_http_code="clinical_deletion_failed",
                        default_message=(
                            "Conversation history was deleted, but clinical data deletion failed. Please retry."
                        ),
                    ) from exc

                current = await asyncio.to_thread(
                    self.journal.get_operation, user_id, operation_id
                )

            if current.phase == ResetOperationPhase.FINALIZATION:
                if current.status == ResetOperationStatus.RECOVERY_REQUIRED:
                    current = await asyncio.to_thread(
                        self.journal.transition_operation,
                        user_id,
                        operation_id,
                        ResetOperationStatus.FINALIZATION_PENDING,
                        claim=claim,
                    )
                claim = await asyncio.to_thread(self._renew_clinical_claim, claim)
                try:
                    if not await asyncio.to_thread(
                        self.repository.are_clinical_records_empty, user_id
                    ):
                        raise RuntimeError("Clinical records remained prior to finalization.")
                    await self._verify_adk_chat_empty(user_id, set())
                except StaleResetClaimDomainError:
                    raise
                except Exception as exc:
                    logger.error(
                        "Finalization emptiness check failed (user_id=%s op=%s): %s",
                        user_id,
                        operation_id,
                        type(exc).__name__,
                    )
                    raise self._map_stage_failure(
                        exc,
                        claim=claim,
                        default_failure_code="CLINICAL_DELETION_FAILED",
                        default_http_code="clinical_deletion_failed",
                        default_message=(
                            "Unable to verify workspace deletion before finalization. Please retry."
                        ),
                    ) from exc

                try:
                    completion_auth = await asyncio.to_thread(
                        self.repository.get_completion_authorization,
                        user_id,
                        operation_id,
                        claim=claim,
                    )
                    if completion_auth is None:
                        raise RuntimeError("Missing completion authorization for finalization.")
                    await asyncio.to_thread(
                        self._reopen_chat_gate_with_auth,
                        completion_auth=completion_auth,
                        chat_claim=chat_claim,
                    )
                except StaleResetClaimDomainError:
                    raise
                except Exception as exc:
                    logger.error(
                        "Chat gate reopening failed during finalization (user_id=%s op=%s): %s",
                        user_id,
                        operation_id,
                        type(exc).__name__,
                    )
                    raise self._map_stage_failure(
                        exc,
                        claim=claim,
                        default_failure_code="CHAT_GATE_REOPEN_FAILED",
                        default_http_code="chat_gate_reopen_failed",
                        default_message=(
                            "Workspace data was deleted, but conversation access could not be reopened yet. Please retry."
                        ),
                    ) from exc

                try:
                    await asyncio.to_thread(
                        self.repository.finalize_reset_operation,
                        user_id,
                        operation_id,
                        claim=claim,
                    )
                except StaleResetClaimDomainError:
                    raise
                except Exception as exc:
                    logger.error(
                        "Clinical finalization commit failed (user_id=%s op=%s): %s",
                        user_id,
                        operation_id,
                        type(exc).__name__,
                    )
                    raise self._map_stage_failure(
                        exc,
                        claim=claim,
                        default_failure_code="CLINICAL_FINALIZATION_FAILED",
                        default_http_code="clinical_finalization_failed",
                        default_message=(
                            "Unable to finalize reset completion right now. Please retry."
                        ),
                    ) from exc

            both_open = await asyncio.to_thread(self._are_both_gates_open, user_id)
            if not both_open:
                raise self._map_stage_failure(
                    RuntimeError("Mutation gates failed final post-completion verification."),
                    claim=claim,
                    default_failure_code="GATE_VERIFICATION_FAILED",
                    default_http_code="gate_verification_failed",
                    default_message="Reset gates did not verify open. Please retry.",
                )

            return UserDataResetData(
                operation_id=operation_id,
                status=ResetOperationStatus.COMPLETED.value,
                phase=ResetOperationPhase.COMPLETED.value,
                reset_completed=True,
                account_retained=True,
                other_sessions_revoked=True,
            )
        except StaleResetClaimDomainError:
            logger.warning(
                "Reset worker claim superseded or revoked (user_id=%s op=%s gen=%s); halting.",
                user_id,
                operation_id,
                claim.claim_generation,
            )
            latest = await asyncio.to_thread(
                self.journal.get_operation, user_id, operation_id
            )
            if latest.status == ResetOperationStatus.COMPLETED:
                return await self._verify_or_reconcile_completed_operation(
                    user_id, operation_id
                )
            return UserDataResetData(
                operation_id=operation_id,
                status=latest.status.value,
                phase=latest.phase.value,
                reset_completed=False,
                account_retained=True,
                other_sessions_revoked=False,
            )
        finally:
            try:
                await asyncio.to_thread(
                    self.repository.release_reset_operation_claim,
                    claim,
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
            return await self._verify_or_reconcile_completed_operation(
                user_id, record.operation_id
            )

        try:
            claim, chat_claim, latest = await asyncio.to_thread(
                self._acquire_ownership_handoff,
                user_id,
                record.operation_id,
            )
        except StaleResetClaimDomainError:
            latest = await asyncio.to_thread(
                self.journal.get_operation, user_id, record.operation_id
            )
            if latest.status == ResetOperationStatus.COMPLETED:
                return await self._verify_or_reconcile_completed_operation(
                    user_id, latest.operation_id
                )
            return UserDataResetData(
                operation_id=latest.operation_id,
                status=latest.status.value,
                phase=latest.phase.value,
                reset_completed=False,
                account_retained=True,
                other_sessions_revoked=False,
            )

        if latest.status == ResetOperationStatus.COMPLETED:
            return await self._verify_or_reconcile_completed_operation(
                user_id, latest.operation_id
            )
        if claim is None:
            return UserDataResetData(
                operation_id=latest.operation_id,
                status=latest.status.value,
                phase=latest.phase.value,
                reset_completed=False,
                account_retained=True,
                other_sessions_revoked=False,
            )

        return await self._run_claimed_operation(
            claim,
            chat_claim,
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
            return await self._verify_or_reconcile_completed_operation(
                user_id, record.operation_id
            )

        try:
            claim, chat_claim, latest = await asyncio.to_thread(
                self._acquire_ownership_handoff,
                user_id,
                record.operation_id,
            )
        except StaleResetClaimDomainError:
            latest = await asyncio.to_thread(
                self.journal.get_operation, user_id, record.operation_id
            )
            if latest.status == ResetOperationStatus.COMPLETED:
                return await self._verify_or_reconcile_completed_operation(
                    user_id, latest.operation_id
                )
            return UserDataResetData(
                operation_id=latest.operation_id,
                status=latest.status.value,
                phase=latest.phase.value,
                reset_completed=False,
                account_retained=True,
                other_sessions_revoked=False,
            )

        if latest.status == ResetOperationStatus.COMPLETED:
            return await self._verify_or_reconcile_completed_operation(
                user_id, latest.operation_id
            )
        if claim is None:
            return UserDataResetData(
                operation_id=latest.operation_id,
                status=latest.status.value,
                phase=latest.phase.value,
                reset_completed=False,
                account_retained=True,
                other_sessions_revoked=False,
            )

        return await self._run_claimed_operation(
            claim,
            chat_claim,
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
        """Claim and recover incomplete reset operations and reconcile completed chat gates."""
        incomplete = await asyncio.to_thread(
            self.repository.list_incomplete_reset_operations
        )
        recovered_ids: list[str] = []
        for op in incomplete:
            try:
                claim, chat_claim, latest = await asyncio.to_thread(
                    self._acquire_ownership_handoff,
                    op.user_id,
                    op.operation_id,
                )
            except (ResetOperationNotFoundError, StaleResetClaimDomainError):
                continue
            if claim is None or latest.status == ResetOperationStatus.COMPLETED:
                continue
            try:
                res = await self._run_claimed_operation(
                    claim,
                    chat_claim,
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

        if self.chat_fence_store is not None:
            closed_gates = await asyncio.to_thread(
                self.chat_fence_store.list_closed_gate_operations
            )
            for uid, op_id in closed_gates:
                comp_auth = await asyncio.to_thread(
                    self.repository.get_completion_authorization, uid, op_id
                )
                if comp_auth is None:
                    continue
                try:
                    await asyncio.to_thread(
                        self.chat_fence_store.reconcile_completed_gate,
                        comp_auth,
                        clinical_verifier=self.repository.verify_completion_authorization,
                    )
                except Exception as exc:
                    logger.warning(
                        "Startup completed-gate reconciliation deferred op=%s: %s",
                        op_id,
                        type(exc).__name__,
                    )
        return recovered_ids

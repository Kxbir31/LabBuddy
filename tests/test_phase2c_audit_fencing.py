"""Deterministic concurrency, cross-DB ADK fencing, claim-generation, and heartbeat tests."""

from __future__ import annotations

import asyncio
import datetime
import sqlite3
import types as py_types
from pathlib import Path
from typing import Any

import pytest
from google.adk.agents import LlmAgent
from google.adk.events import Event
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.sessions.base_session_service import ListSessionsResponse
from google.genai import types

import database.migrations as mig_mod
from app.exceptions import MutationBlockedByResetError, StaleMutationPermitError
from config.settings import Settings
from database.connection import open_connection
from database.migrations import ensure_schema_and_migrate
from database.models import (
    DateSource,
    ResetOperationPhase,
    ResetOperationStatus,
    ResetWorkerClaim,
)
from database.repository import ReportRepository
from database.schema import V5_DDL_STATEMENTS
from agents.adk_sessions import (
    FencedSqliteSessionService,
    bind_chat_reset_claim,
    bind_chat_writer_permit,
)
from agents.chat_fence import ChatFenceStore
from agents.longitudinal_chat_agent import CHAT_APP_NAME
from services.application.chat_service import LongitudinalChatService
from services.application.reset_journal_service import ResetJournalService
from services.application.reset_orchestrator import ResetOrchestrator
from services.errors import (
    MutationBlockedByResetDomainError,
    StaleMutationPermitDomainError,
    StaleResetClaimDomainError,
)
from services.result_schemas import ParseOutcome
from services.schemas import IngestedReport, LabeledDate, ReportMetadata


class _StaticGreetingLlm(BaseLlm):
    model: str = "fencing-test-llm"
    reply_text: str = "Hello! Your records are ready."

    async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False):
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text=self.reply_text)])
        )


def _count_chat_rows(chat_db: Path, user_id: str) -> tuple[int, int, int]:
    conn = sqlite3.connect(chat_db)
    try:
        sess = int(
            conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE app_name = ? AND user_id = ?;",
                (CHAT_APP_NAME, user_id),
            ).fetchone()[0]
        )
        evts = int(
            conn.execute(
                "SELECT COUNT(*) FROM events WHERE app_name = ? AND user_id = ?;",
                (CHAT_APP_NAME, user_id),
            ).fetchone()[0]
        )
        ustates = int(
            conn.execute(
                "SELECT COUNT(*) FROM user_states WHERE app_name = ? AND user_id = ?;",
                (CHAT_APP_NAME, user_id),
            ).fetchone()[0]
        )
        return sess, evts, ustates
    finally:
        conn.close()


def _sample_report(file_hash: str) -> tuple[IngestedReport, ParseOutcome]:
    return (
        IngestedReport(
            file_name=f"{file_hash}.pdf",
            file_hash=file_hash,
            page_texts=["Lab"],
            raw_rows=[],
            metadata=ReportMetadata(
                report_date=LabeledDate(
                    value=datetime.date(2026, 6, 1),
                    label="Report Date",
                    is_ambiguous=False,
                ),
                lab_name="City Lab",
                page_count=1,
            ),
        ),
        ParseOutcome(results=[], unparsed_rows=[]),
    )


def test_adk_pause_after_permit_check_rejected_by_chat_db_tx_fence(
    tmp_path: Path,
) -> None:
    """Exact 6-step race: worker pauses after permit check; reset completes; stale append is rejected."""
    clin_db = tmp_path / "clin.db"
    chat_db = tmp_path / "chat.db"
    repo = ReportRepository(clin_db)
    repo.create_user("u1", "u1@example.com", "U1", "hash")

    ss = FencedSqliteSessionService(str(chat_db))
    assert ss.fence_store is not None
    orch = ResetOrchestrator(
        repository=repo,
        session_service=ss,
        chat_db_path=chat_db,
        drain_timeout_seconds=0.05,
        lease_seconds=5.0,
    )

    async def _run() -> None:
        # Unbound writes must fail closed.
        with pytest.raises(StaleMutationPermitDomainError):
            await ss.create_session(app_name=CHAT_APP_NAME, user_id="u1")

        # Seed an existing session with an event and user:-scoped state so reset must delete all three.
        seed_permit = ss.fence_store.acquire_write_permit("u1", "seed", ttl_seconds=10.0)
        with bind_chat_writer_permit(seed_permit):
            existing_sess = await ss.create_session(
                app_name=CHAT_APP_NAME,
                user_id="u1",
                state={"user:pref": "calm"},
            )
            await ss.append_event(
                existing_sess,
                Event(
                    author="user",
                    content=types.Content(role="user", parts=[types.Part(text="hi")]),
                ),
            )
        ss.fence_store.release_write_permit(seed_permit)
        assert _count_chat_rows(chat_db, "u1") == (1, 1, 1)

        # Sequence:
        # 1) Chat worker acquires valid permit (gen=1) and passes outer clinical check.
        # 2) Worker pauses at barrier before ADK append_event SQLite transaction.
        # 3-5) Reset closes chat gate (bumping gen=2), expires short permit, deletes sessions/events/user_states, verifies empty.
        # 6) Worker resumes and attempts append_event -> rejected inside BEGIN IMMEDIATE!
        paused_before_append = asyncio.Event()
        resume_stale_append = asyncio.Event()
        orig_append = ss.append_event

        async def _paused_append(sess: Any, ev: Event) -> Event:
            paused_before_append.set()
            await resume_stale_append.wait()
            return await orig_append(sess, ev)

        async def _chat_worker() -> None:
            permit = ss.fence_store.acquire_write_permit(
                "u1", "stalled_turn", worker_id="chat-w1", ttl_seconds=0.05
            )
            with bind_chat_writer_permit(permit):
                await _paused_append(
                    existing_sess,
                    Event(
                        author="labbuddy_longitudinal_assistant",
                        content=types.Content(
                            role="model", parts=[types.Part(text="STALE_TEXT")]
                        ),
                    ),
                )

        worker_task = asyncio.create_task(_chat_worker())
        await paused_before_append.wait()

        # Wait past short permit TTL so drain expires old permit cleanly, then run full reset.
        await asyncio.sleep(0.08)
        reset_res = await orch.execute_reset(
            user_id="u1", idempotency_key="fence-race-1", drain_timeout_seconds=0.1
        )
        assert reset_res.reset_completed is True
        assert _count_chat_rows(chat_db, "u1") == (0, 0, 0)

        # Step 6: Old worker resumes after reset completed (gate reopened at gen=3).
        # Must STILL be rejected because permit gen=1 != gen=3 (and state='EXPIRED').
        resume_stale_append.set()
        with pytest.raises((StaleMutationPermitDomainError, MutationBlockedByResetDomainError)):
            await worker_task

        assert _count_chat_rows(chat_db, "u1") == (0, 0, 0)

        # Also test worker resuming WHILE reset gate is actively closed (before reset finishes):
        closed_permit = ss.fence_store.acquire_write_permit(
            "u1", "blocked_turn", worker_id="chat-w2", ttl_seconds=10.0
        )
        op_closed, _ = ResetJournalService(repo).create_or_get_operation("u1", "mid-close")
        res_rec, reserved = repo.reserve_reset_takeover(
            "u1", op_closed.operation_id, worker_id="r1", lease_seconds=5.0
        )
        assert reserved is True
        _cg, revoked_rfg = ss.fence_store.revoke_chat_reset_ownership(
            "u1",
            operation_id=op_closed.operation_id,
            reserved_generation=res_rec.claim_generation,
            pending_worker_id="r1",
        )
        act_rec = repo.activate_reset_takeover(
            "u1",
            op_closed.operation_id,
            worker_id="r1",
            claim_generation=res_rec.claim_generation,
            lease_seconds=5.0,
        )
        op_closed_claim = ResetOrchestrator._make_claim(act_rec)
        chat_closed_claim = ss.fence_store.activate_chat_reset_ownership(
            "u1",
            operation_id=op_closed.operation_id,
            claim_generation=op_closed_claim.claim_generation,
            worker_id="r1",
            expected_reset_fence_generation=revoked_rfg,
            lease_expires_at=op_closed_claim.lease_expires_at,
        )
        with pytest.raises((MutationBlockedByResetDomainError, StaleMutationPermitDomainError)):
            with bind_chat_writer_permit(closed_permit):
                await orig_append(
                    existing_sess,
                    Event(
                        author="user",
                        content=types.Content(role="user", parts=[types.Part(text="LATE")]),
                    ),
                )
        ss.fence_store.release_write_permit(closed_permit)
        # Complete op_closed cleanly so u1 starts open for the full send_message barrier test.
        svc = LongitudinalChatService(
            repository=repo,
            session_service=ss,
            ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
            permit_ttl_seconds=0.35,
            heartbeat_interval_seconds=5.0,
            agent_builder=lambda *, tools: LlmAgent(
                name="labbuddy_longitudinal_assistant",
                model=_StaticGreetingLlm(),
                instruction="Test",
                tools=tools,
            ),
        )
        repo.transition_reset_operation(
            "u1",
            op_closed.operation_id,
            ResetOperationStatus.CHAT_DELETE_PENDING,
            transition_validator=lambda _c, _t: ResetOperationPhase.CHAT_DELETE,
            claim=op_closed_claim,
        )
        repo.transition_reset_operation(
            "u1",
            op_closed.operation_id,
            ResetOperationStatus.CLINICAL_DELETE_PENDING,
            transition_validator=lambda _c, _t: ResetOperationPhase.CLINICAL_DELETE,
            claim=op_closed_claim,
        )
        comp_auth = repo.delete_all_user_data(
            "u1",
            operation_id=op_closed.operation_id,
            claim=op_closed_claim,
        )
        assert comp_auth is not None
        ss.fence_store.reopen_gate_after_reset(
            comp_auth,
            chat_generation=chat_closed_claim.chat_generation,
            reset_fence_generation=chat_closed_claim.reset_fence_generation,
            clinical_verifier=repo.verify_completion_authorization,
        )

        created = await svc.create_session("u1")
        pause_after_guard = asyncio.Event()
        resume_after_reset = asyncio.Event()

        async def _guarded_pause_append(sess: Any, ev: Event) -> Event:
            pause_after_guard.set()
            await resume_after_reset.wait()
            return await orig_append(sess, ev)

        ss.append_event = _guarded_pause_append  # type: ignore[method-assign]
        try:
            send_task = asyncio.create_task(
                svc.send_message("u1", created.session_id, "Hello")
            )
            await asyncio.wait_for(pause_after_guard.wait(), timeout=5.0)
            # Let the un-heartbeated 0.35s permit expire while paused after the guard check.
            await asyncio.sleep(0.40)
            r_done = await orch.execute_reset(
                user_id="u1", idempotency_key="after-guard-race", drain_timeout_seconds=0.1
            )
            assert r_done.reset_completed is True
            assert _count_chat_rows(chat_db, "u1") == (0, 0, 0)
            resume_after_reset.set()
            with pytest.raises((StaleMutationPermitError, MutationBlockedByResetError)):
                await send_task
            assert _count_chat_rows(chat_db, "u1") == (0, 0, 0)
        finally:
            ss.append_event = orig_append  # type: ignore[method-assign]
        await ss.close()

    asyncio.run(_run())


def test_adk_commit_just_before_fence_close_is_deleted_and_stale_create_session_blocked(
    tmp_path: Path,
) -> None:
    """Reverse ordering commits cleanly and is deleted; stale create_session is rejected inside TX."""
    clin_db = tmp_path / "clin_rev.db"
    chat_db = tmp_path / "chat_rev.db"
    repo = ReportRepository(clin_db)
    repo.create_user("u1", "u1@example.com", "U1", "hash")

    ss = FencedSqliteSessionService(str(chat_db))
    assert ss.fence_store is not None
    orch = ResetOrchestrator(
        repository=repo,
        session_service=ss,
        chat_db_path=chat_db,
        drain_timeout_seconds=1.0,
        lease_seconds=5.0,
    )

    async def _run() -> None:
        # 1) Reverse ordering: ADK session + event commit BEFORE reset closes fence -> reset deletes both.
        committed_before_fence = asyncio.Event()
        reset_can_close = asyncio.Event()

        async def _writer_before_reset() -> None:
            cp = ss.fence_store.acquire_write_permit("u1", "early_write", ttl_seconds=5.0)
            try:
                with bind_chat_writer_permit(cp):
                    s = await ss.create_session(
                        app_name=CHAT_APP_NAME,
                        user_id="u1",
                        state={"user:note": "persisted"},
                    )
                    await ss.append_event(
                        s,
                        Event(
                            author="user",
                            content=types.Content(
                                role="user", parts=[types.Part(text="EARLY_EVENT")]
                            ),
                        ),
                    )
                committed_before_fence.set()
            finally:
                ss.fence_store.release_write_permit(cp)

        async def _reset_after_commit() -> Any:
            await committed_before_fence.wait()
            reset_can_close.set()
            return await orch.execute_reset(
                user_id="u1", idempotency_key="rev-reset"
            )

        _, reset_res = await asyncio.gather(_writer_before_reset(), _reset_after_commit())
        assert reset_res.reset_completed is True
        assert _count_chat_rows(chat_db, "u1") == (0, 0, 0)

        # 2) Stale ADK create_session: permit acquired before reset, paused until after reset finishes.
        stale_create_permit = ss.fence_store.acquire_write_permit(
            "u1", "create_sess_op", worker_id="stale-creator", ttl_seconds=0.05
        )
        await asyncio.sleep(0.08)
        reset2 = await orch.execute_reset(
            user_id="u1", idempotency_key="rev-reset-2", drain_timeout_seconds=0.1
        )
        assert reset2.reset_completed is True

        with pytest.raises(StaleMutationPermitDomainError):
            with bind_chat_writer_permit(stale_create_permit):
                await ss.create_session(app_name=CHAT_APP_NAME, user_id="u1")

        assert _count_chat_rows(chat_db, "u1") == (0, 0, 0)
        await ss.close()

    asyncio.run(_run())


def test_reset_worker_claim_fencing_blocks_expired_worker_everywhere(
    tmp_path: Path,
) -> None:
    """After Worker 2 takes over, expired Worker 1 cannot transition, delete chat/clinical, or reopen gates."""
    clin_db = tmp_path / "claim_fence.db"
    chat_db = tmp_path / "claim_fence_chat.db"
    repo = ReportRepository(clin_db)
    repo.create_user("u1", "u1@example.com", "U1", "hash")
    repo.save_report(
        "u1",
        *_sample_report("h-claim-1"),
        datetime.date(2026, 6, 1),
        DateSource.PARSED,
        rebuild_memory=False,
    )

    ss = FencedSqliteSessionService(str(chat_db))
    assert ss.fence_store is not None
    journal = ResetJournalService(repo)
    op, _ = journal.create_or_get_operation("u1", "claim-fence-key")

    async def _run() -> None:
        # Seed a chat session.
        cp = ss.fence_store.acquire_write_permit("u1", "seed", ttl_seconds=5.0)
        with bind_chat_writer_permit(cp):
            sess = await ss.create_session(app_name=CHAT_APP_NAME, user_id="u1")
        ss.fence_store.release_write_permit(cp)

        # Worker 1 runs 4-stage handoff (claim_generation=1) with a short lease.
        r1_res, ok1 = repo.reserve_reset_takeover(
            "u1", op.operation_id, worker_id="w1", lease_seconds=0.05
        )
        assert ok1 is True and r1_res.claim_generation == 1
        _cg1, rfg1 = ss.fence_store.revoke_chat_reset_ownership(
            "u1", operation_id=op.operation_id, reserved_generation=1, pending_worker_id="w1"
        )
        rec1 = repo.activate_reset_takeover(
            "u1", op.operation_id, worker_id="w1", claim_generation=1, lease_seconds=0.05
        )
        claim_w1 = ResetOrchestrator._make_claim(rec1)
        chat_claim_w1 = ss.fence_store.activate_chat_reset_ownership(
            "u1",
            operation_id=op.operation_id,
            claim_generation=1,
            worker_id="w1",
            expected_reset_fence_generation=rfg1,
            lease_expires_at=claim_w1.lease_expires_at,
        )
        repo.close_mutation_gate("u1", op.operation_id, claim=claim_w1)
        journal.transition_operation(
            "u1", op.operation_id, ResetOperationStatus.CHAT_DELETE_PENDING, claim=claim_w1
        )

        # Let W1's lease become eligible for takeover, then W2 runs full 4-stage handoff (gen=2).
        await asyncio.sleep(0.08)
        with pytest.raises(StaleResetClaimDomainError):
            repo.renew_reset_claim(claim_w1, lease_seconds=10.0)

        r2_res, ok2 = repo.reserve_reset_takeover(
            "u1", op.operation_id, worker_id="w2", lease_seconds=10.0
        )
        assert ok2 is True and r2_res.claim_generation == 2
        _cg2, rfg2 = ss.fence_store.revoke_chat_reset_ownership(
            "u1", operation_id=op.operation_id, reserved_generation=2, pending_worker_id="w2"
        )
        rec2 = repo.activate_reset_takeover(
            "u1", op.operation_id, worker_id="w2", claim_generation=2, lease_seconds=10.0
        )
        claim_w2 = ResetOrchestrator._make_claim(rec2)
        # Concurrent active claim cannot be reserved by W3 before lease expiry.
        _, ok3 = repo.reserve_reset_takeover(
            "u1", op.operation_id, worker_id="w3", lease_seconds=10.0
        )
        assert ok3 is False

        chat_claim_w2 = ss.fence_store.activate_chat_reset_ownership(
            "u1",
            operation_id=op.operation_id,
            claim_generation=2,
            worker_id="w2",
            expected_reset_fence_generation=rfg2,
            lease_expires_at=claim_w2.lease_expires_at,
        )

        # Now test EVERY stale W1 operation MUST fail and mutate zero state:
        with pytest.raises(StaleResetClaimDomainError):
            journal.transition_operation(
                "u1",
                op.operation_id,
                ResetOperationStatus.CLINICAL_DELETE_PENDING,
                claim=claim_w1,
            )
        with pytest.raises(StaleResetClaimDomainError):
            journal.record_failure(
                "u1", op.operation_id, "STALE_FAILURE", claim=claim_w1
            )
        with pytest.raises(StaleResetClaimDomainError):
            repo.close_mutation_gate("u1", op.operation_id, claim=claim_w1)
        with pytest.raises(StaleResetClaimDomainError):
            ss.fence_store.revoke_chat_reset_ownership(
                "u1", operation_id=op.operation_id, reserved_generation=1, pending_worker_id="w1"
            )
        with pytest.raises(StaleResetClaimDomainError):
            with bind_chat_reset_claim(chat_claim_w1):
                await ss.delete_session(
                    app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.id
                )
        with pytest.raises(StaleResetClaimDomainError):
            with bind_chat_reset_claim(chat_claim_w1):
                await ss.delete_user_states_for_reset(app_name=CHAT_APP_NAME, user_id="u1")
        assert _count_chat_rows(chat_db, "u1")[0] == 1

        with pytest.raises(StaleResetClaimDomainError):
            repo.delete_all_user_data("u1", operation_id=op.operation_id, claim=claim_w1)
        assert len(repo.list_reports("u1")) == 1

        from database.models import ResetCompletionAuthorization

        forged_w1_auth = ResetCompletionAuthorization(
            operation_id=op.operation_id,
            user_id="u1",
            worker_id="w1",
            claim_generation=1,
            completion_token="forged",
        )
        with pytest.raises(StaleResetClaimDomainError):
            ss.fence_store.reopen_gate_after_reset(
                forged_w1_auth, clinical_verifier=repo.verify_completion_authorization
            )
        assert repo.release_reset_operation_claim(claim_w1) is False
        current = journal.get_operation("u1", op.operation_id)
        assert (current.worker_id, current.claim_generation) == ("w2", 2)

        # W2 executes cleanly to completion and reopens both gates with issued completion_auth!
        with bind_chat_reset_claim(chat_claim_w2):
            await ss.delete_session(
                app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.id
            )
            await ss.delete_user_states_for_reset(app_name=CHAT_APP_NAME, user_id="u1")
        journal.transition_operation(
            "u1",
            op.operation_id,
            ResetOperationStatus.CLINICAL_DELETE_PENDING,
            claim=claim_w2,
        )
        comp_auth = repo.delete_all_user_data(
            "u1", operation_id=op.operation_id, claim=claim_w2
        )
        assert comp_auth is not None
        ss.fence_store.reopen_gate_after_reset(
            comp_auth,
            chat_generation=chat_claim_w2.chat_generation,
            reset_fence_generation=chat_claim_w2.reset_fence_generation,
            clinical_verifier=repo.verify_completion_authorization,
        )
        done = journal.get_operation("u1", op.operation_id)
        assert done.status == ResetOperationStatus.COMPLETED
        assert _count_chat_rows(chat_db, "u1") == (0, 0, 0)
        assert repo.list_reports("u1") == []
        await ss.close()

    asyncio.run(_run())


def test_claim_renewal_during_lengthy_paginated_deletion(tmp_path: Path) -> None:
    """Paginated deletion exceeding initial lease_seconds succeeds by renewing the active claim."""
    clin_db = tmp_path / "paginate_renew.db"
    chat_db = tmp_path / "paginate_renew_chat.db"
    repo = ReportRepository(clin_db)
    repo.create_user("u1", "u1@example.com", "U1", "hash")

    ss = FencedSqliteSessionService(str(chat_db))
    assert ss.fence_store is not None
    # Minimum lease in ResetOrchestrator is 0.20s; 4 pages * 0.08s = 0.32s (> 0.20s).
    orch = ResetOrchestrator(
        repository=repo,
        session_service=ss,
        chat_db_path=chat_db,
        drain_timeout_seconds=0.5,
        lease_seconds=0.20,
        worker_id="paginating-worker",
    )

    async def _run() -> None:
        cp = ss.fence_store.acquire_write_permit("u1", "seed", ttl_seconds=10.0)
        created_ids: list[str] = []
        with bind_chat_writer_permit(cp):
            for _ in range(4):
                s = await ss.create_session(app_name=CHAT_APP_NAME, user_id="u1")
                created_ids.append(s.id)
        ss.fence_store.release_write_permit(cp)

        orig_list = ss.list_sessions
        list_calls = 0

        async def _slow_paginated_list(
            *, app_name: str, user_id: str | None = None, page_token: str | None = None
        ) -> Any:
            nonlocal list_calls
            list_calls += 1
            await asyncio.sleep(0.08)
            full = await orig_list(app_name=app_name, user_id=user_id)
            if not full.sessions:
                return ListSessionsResponse(sessions=[])
            first = full.sessions[0]
            next_tok = f"page-{list_calls}" if len(full.sessions) > 1 else None
            return py_types.SimpleNamespace(sessions=[first], next_page_token=next_tok)

        ss.list_sessions = _slow_paginated_list  # type: ignore[method-assign]
        try:
            res = await orch.execute_reset(
                user_id="u1", idempotency_key="long-pagination"
            )
            assert res.reset_completed is True
        finally:
            ss.list_sessions = orig_list  # type: ignore[method-assign]

        assert list_calls >= 4
        assert _count_chat_rows(chat_db, "u1") == (0, 0, 0)
        await ss.close()

    asyncio.run(_run())


def test_long_running_chat_permit_heartbeat_keeps_healthy_turn_alive_and_blocks_expired_permits(
    tmp_path: Path,
) -> None:
    """Healthy chat LLM work exceeding permit TTL keeps both permits alive via heartbeat & stays non-drainable."""
    clin_db = tmp_path / "hb.db"
    chat_db = tmp_path / "hb_chat.db"
    repo = ReportRepository(clin_db)
    repo.create_user("u1", "u1@example.com", "U1", "hash")
    repo.create_user("u2", "u2@example.com", "U2", "hash")

    ss = FencedSqliteSessionService(str(chat_db))
    assert ss.fence_store is not None
    orch = ResetOrchestrator(
        repository=repo,
        session_service=ss,
        chat_db_path=chat_db,
        drain_timeout_seconds=0.10,
        lease_seconds=5.0,
    )

    llm_entered = asyncio.Event()
    release_llm = asyncio.Event()

    class _BarrierSlowLlm(BaseLlm):
        model: str = "barrier-slow-llm"

        async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False):
            llm_entered.set()
            await release_llm.wait()
            yield LlmResponse(
                content=types.Content(
                    role="model", parts=[types.Part(text="Hello! Here to help.")]
                )
            )

    async def _run() -> None:
        # 1) Long-running healthy chat (> 2x TTL=0.30s) with no reset -> completes & commits cleanly!
        fast_svc = LongitudinalChatService(
            repository=repo,
            session_service=ss,
            ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
            permit_ttl_seconds=0.30,
            heartbeat_interval_seconds=0.05,
            agent_builder=lambda *, tools: LlmAgent(
                name="labbuddy_longitudinal_assistant",
                model=_StaticGreetingLlm(),
                instruction="Test",
                tools=tools,
            ),
        )
        sess_happy = await fast_svc.create_session("u2")
        llm_entered.clear()
        release_llm.clear()
        slow_happy_svc = LongitudinalChatService(
            repository=repo,
            session_service=ss,
            ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
            permit_ttl_seconds=0.30,
            heartbeat_interval_seconds=0.05,
            agent_builder=lambda *, tools: LlmAgent(
                name="labbuddy_longitudinal_assistant",
                model=_BarrierSlowLlm(),
                instruction="Test",
                tools=tools,
            ),
        )
        happy_task = asyncio.create_task(
            slow_happy_svc.send_message("u2", sess_happy.session_id, "Hi!")
        )
        await llm_entered.wait()
        # Hold LLM for 0.65s (> 2x 0.30s TTL) so heartbeats must keep both clinical & chat permits alive.
        await asyncio.sleep(0.65)
        assert repo.count_active_mutation_permits("u2") == 1
        assert ss.fence_store.count_active_write_permits("u2") == 1
        release_llm.set()
        happy_reply = await happy_task
        assert happy_reply.grounding_status == "VALID"
        assert repo.count_active_mutation_permits("u2") == 0
        assert ss.fence_store.count_active_write_permits("u2") == 0
        assert _count_chat_rows(chat_db, "u2") == (1, 3, 0)

        # 2) Long-running healthy chat for u1 while Reset tries to drain for 0.20s (> 0.12s TTL):
        # Reset MUST NOT falsely consider healthy operation drained; returns 202 Accepted!
        # Then when chat finishes LLM and hits ADK/clinical fence, it is rejected 409 & retry completes reset!
        llm_entered.clear()
        release_llm.clear()
        svc_u1 = LongitudinalChatService(
            repository=repo,
            session_service=ss,
            ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
            permit_ttl_seconds=0.25,
            heartbeat_interval_seconds=0.05,
            agent_builder=lambda *, tools: LlmAgent(
                name="labbuddy_longitudinal_assistant",
                model=_BarrierSlowLlm(),
                instruction="Test",
                tools=tools,
            ),
        )
        sess_u1 = await svc_u1.create_session("u1")
        chat_task = asyncio.create_task(
            svc_u1.send_message("u1", sess_u1.session_id, "Hello")
        )
        await llm_entered.wait()

        drain_res = await orch.execute_reset(
            user_id="u1",
            idempotency_key="healthy-drain",
            drain_timeout_seconds=0.40,
        )
        assert drain_res.reset_completed is False
        assert drain_res.status == "REQUESTED"
        assert repo.count_active_mutation_permits("u1") == 1
        assert ss.fence_store.count_active_write_permits("u1") == 1

        # Unblock LLM call: worker attempts to persist after reset closed fences -> fails 409 cleanly & releases permits!
        release_llm.set()
        with pytest.raises((MutationBlockedByResetError, StaleMutationPermitError)):
            await chat_task

        assert repo.count_active_mutation_permits("u1") == 0
        assert ss.fence_store.count_active_write_permits("u1") == 0

        # Retry completes u1's reset cleanly while u2's session/events remain untouched!
        retry_res = await orch.retry_operation(
            user_id="u1", operation_id=drain_res.operation_id
        )
        assert retry_res.reset_completed is True
        assert _count_chat_rows(chat_db, "u1") == (0, 0, 0)
        assert _count_chat_rows(chat_db, "u2") == (1, 3, 0)

        # 3) Expired permits cannot be revived by heartbeat either in clinical or chat DB.
        exp_clin = repo.acquire_mutation_permit("u2", "exp", worker_id="d1", ttl_seconds=0.05)
        exp_chat = ss.fence_store.acquire_write_permit("u2", "exp", worker_id="d1", ttl_seconds=0.05)
        await asyncio.sleep(0.08)
        with pytest.raises(StaleMutationPermitDomainError):
            repo.heartbeat_mutation_permit(exp_clin, ttl_seconds=10.0)
        with pytest.raises(StaleMutationPermitDomainError):
            ss.fence_store.heartbeat_write_permit(exp_chat, ttl_seconds=10.0)

        await ss.close()

    asyncio.run(_run())


def test_concurrent_multi_worker_recovery_and_v5_to_v6_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent startup recovery with barrier & claim_generation=1; v5->v6 additive migration."""
    # 1) v5 -> v6 additive migration and rollback check
    v5_db = tmp_path / "mig_v5.db"
    with open_connection(v5_db) as conn:
        conn.execute("BEGIN IMMEDIATE;")
        for stmt in V5_DDL_STATEMENTS:
            conn.execute(stmt)
        mig_mod.seed_parameter_registry_in_tx(conn)
        conn.execute(
            "INSERT INTO users (id, email, full_name, password_hash, is_active, created_at) "
            "VALUES ('uv5', 'v5@example.com', 'V5', 'h', 1, '2026-06-01T00:00:00+00:00');"
        )
        conn.execute(
            "INSERT INTO user_reset_operations "
            "(operation_id, user_id, idempotency_key, status, phase, attempt_count, created_at, updated_at) "
            "VALUES ('op-v5', 'uv5', 'k-v5', 'RECOVERY_REQUIRED', 'CLINICAL_DELETE', 1, '2026-06-01T00:00:00+00:00', '2026-06-01T00:00:00+00:00');"
        )
        conn.execute("PRAGMA user_version = 5;")
        conn.commit()

    # Verify v5 -> v6 rollback on FK violation leaves user_version == 5 and no claim_generation column,
    # then after fixing the orphan row migrates cleanly to v6 preserving op-v5!
    with open_connection(v5_db) as conn:
        conn.execute("PRAGMA foreign_keys = OFF;")
        conn.execute(
            "INSERT INTO reports (id, user_id, file_hash, file_name, report_date, date_source, page_count, uploaded_at) "
            "VALUES (999, 'missing-user', 'fk-bad', 'bad.pdf', '2026-06-01', 'parsed', 1, '2026-06-01T00:00:00+00:00');"
        )
        conn.commit()
    with pytest.raises(RuntimeError, match="Foreign key check failed during v5->v6"):
        ensure_schema_and_migrate(v5_db)
    with open_connection(v5_db) as conn:
        assert conn.execute("PRAGMA user_version;").fetchone()[0] == 5
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(user_reset_operations);").fetchall()}
        assert "claim_generation" not in cols
        conn.execute("DELETE FROM reports WHERE id = 999;")
        conn.commit()

    rep = ensure_schema_and_migrate(v5_db)
    assert (rep.from_version, rep.to_version) == (5, 6)
    with open_connection(v5_db) as conn:
        assert conn.execute("PRAGMA user_version;").fetchone()[0] == 6
        row = conn.execute(
            "SELECT claim_generation FROM user_reset_operations WHERE operation_id='op-v5';"
        ).fetchone()
        assert row is not None and int(row["claim_generation"]) == 0
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []

    # 2) Two workers attempting recovery concurrently -> claim_generation increments once, exactly 1 completes!
    rec_db = tmp_path / "conc_rec.db"
    rec_chat = tmp_path / "conc_rec_chat.db"
    repo_a = ReportRepository(rec_db)
    repo_b = ReportRepository(rec_db)
    repo_a.create_user("u1", "u1@example.com", "U1", "hash")
    repo_a.save_report(
        "u1",
        *_sample_report("h-rec-1"),
        datetime.date(2026, 6, 1),
        DateSource.PARSED,
        rebuild_memory=False,
    )
    op, _ = ResetJournalService(repo_a).create_or_get_operation("u1", "conc-rec-k")

    ss_a = FencedSqliteSessionService(str(rec_chat))
    ss_b = FencedSqliteSessionService(str(rec_chat))
    orch_a = ResetOrchestrator(
        repository=repo_a, session_service=ss_a, chat_db_path=rec_chat, worker_id="rec-a"
    )
    orch_b = ResetOrchestrator(
        repository=repo_b, session_service=ss_b, chat_db_path=rec_chat, worker_id="rec-b"
    )

    async def _run_race() -> None:
        cp = ss_a.fence_store.acquire_write_permit("u1", "seed", ttl_seconds=10.0)  # type: ignore[union-attr]
        with bind_chat_writer_permit(cp):
            await ss_a.create_session(app_name=CHAT_APP_NAME, user_id="u1")
        ss_a.fence_store.release_write_permit(cp)  # type: ignore[union-attr]

        r1, r2 = await asyncio.gather(
            orch_a.recover_incomplete_operations(),
            orch_b.recover_incomplete_operations(),
        )
        assert len(r1) + len(r2) == 1
        final_op = ResetJournalService(repo_a).get_operation("u1", op.operation_id)
        assert final_op.status == ResetOperationStatus.COMPLETED
        assert final_op.claim_generation >= 1
        assert repo_a.list_reports("u1") == []
        assert _count_chat_rows(rec_chat, "u1") == (0, 0, 0)
        await ss_a.close()
        await ss_b.close()

    asyncio.run(_run_race())


def test_cross_db_takeover_gap_rejects_expired_worker_a_and_unpropagated_worker_b(
    tmp_path: Path,
) -> None:
    """Critical takeover gap: after A expires and B takes clinical claim (before B propagates to chat),
    neither expired A nor unpropagated B can delete sessions, user_states, or reopen chat gate."""
    from database.models import ResetChatFenceClaim

    clin_db = tmp_path / "gap_clin.db"
    chat_db = tmp_path / "gap_chat.db"
    repo = ReportRepository(clin_db)
    repo.create_user("u1", "u1@example.com", "U1", "hash")
    repo.save_report(
        "u1",
        *_sample_report("h-gap-1"),
        datetime.date(2026, 6, 1),
        DateSource.PARSED,
        rebuild_memory=False,
    )

    ss_a = FencedSqliteSessionService(str(chat_db))
    ss_b = FencedSqliteSessionService(str(chat_db))
    assert ss_a.fence_store is not None and ss_b.fence_store is not None
    journal = ResetJournalService(repo)
    op, _ = journal.create_or_get_operation("u1", "takeover-gap-k")

    async def _run() -> None:
        cp = ss_a.fence_store.acquire_write_permit("u1", "seed", ttl_seconds=10.0)
        with bind_chat_writer_permit(cp):
            sess = await ss_a.create_session(
                app_name=CHAT_APP_NAME, user_id="u1", state={"user:theme": "calm"}
            )
            await ss_a.append_event(
                sess,
                Event(
                    author="user",
                    content=types.Content(role="user", parts=[types.Part(text="KEEP_UNTIL_B")]),
                ),
            )
        ss_a.fence_store.release_write_permit(cp)
        assert _count_chat_rows(chat_db, "u1") == (1, 1, 1)

        # 1) Worker A owns reset claim gen=1 with a short lease and propagates to chat DB.
        rec_a, ok_a = repo.claim_reset_operation(
            "u1", op.operation_id, worker_id="worker-A", lease_seconds=0.06
        )
        assert ok_a is True
        claim_a = ResetOrchestrator._make_claim(rec_a)
        repo.close_mutation_gate("u1", op.operation_id, claim=claim_a)
        chat_claim_a = ss_a.fence_store.close_gate_for_reset(
            "u1",
            operation_id=op.operation_id,
            claim_generation=1,
            worker_id="worker-A",
            lease_expires_at=claim_a.lease_expires_at,
        )

        # 2) Worker A's lease expires.
        await asyncio.sleep(0.09)

        # 3) Worker B takes over in clinical DB (gen=2), and 4) pauses BEFORE chat propagation!
        b_paused_before_prop = asyncio.Event()
        b_allow_prop = asyncio.Event()
        claim_b_holder: list[ResetWorkerClaim] = []

        async def _worker_b_takeover() -> Any:
            rec_b, ok_b = repo.claim_reset_operation(
                "u1", op.operation_id, worker_id="worker-B", lease_seconds=10.0
            )
            assert ok_b is True and rec_b.claim_generation == 2
            cb = ResetOrchestrator._make_claim(rec_b)
            claim_b_holder.append(cb)
            repo.close_mutation_gate("u1", op.operation_id, claim=cb)
            b_paused_before_prop.set()
            await asyncio.wait_for(b_allow_prop.wait(), timeout=5.0)
            # 7) B propagates its valid claim and completes recovery cleanly!
            chat_b = ss_b.fence_store.close_gate_for_reset(
                "u1",
                operation_id=op.operation_id,
                claim_generation=cb.claim_generation,
                worker_id=cb.worker_id,
                lease_expires_at=cb.lease_expires_at,
            )
            journal.transition_operation(
                "u1", op.operation_id, ResetOperationStatus.CHAT_DELETE_PENDING, claim=cb
            )
            with bind_chat_reset_claim(chat_b):
                await ss_b.delete_session(
                    app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.id
                )
                await ss_b.delete_user_states_for_reset(
                    app_name=CHAT_APP_NAME, user_id="u1"
                )
            journal.transition_operation(
                "u1",
                op.operation_id,
                ResetOperationStatus.CLINICAL_DELETE_PENDING,
                claim=cb,
            )
            repo.delete_all_user_data(
                "u1", operation_id=op.operation_id, claim=cb
            )
            ss_b.fence_store.reopen_gate_after_reset(
                "u1",
                operation_id=op.operation_id,
                claim_generation=cb.claim_generation,
                worker_id=cb.worker_id,
                lease_expires_at=chat_b.lease_expires_at,
                chat_generation=chat_b.chat_generation,
            )
            return cb

        b_task = asyncio.create_task(_worker_b_takeover())
        await asyncio.wait_for(b_paused_before_prop.wait(), timeout=5.0)
        cb = claim_b_holder[0]

        # At this exact instant: clinical DB has (worker-B, gen=2), chat DB STILL has (worker-A, gen=1, expired expiry).
        # 5-6) Worker A MUST be rejected on session deletion, user_state deletion, and gate reopening!
        with pytest.raises(StaleResetClaimDomainError):
            with bind_chat_reset_claim(chat_claim_a):
                await ss_a.delete_session(
                    app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.id
                )
        with pytest.raises(StaleResetClaimDomainError):
            with bind_chat_reset_claim(chat_claim_a):
                await ss_a.delete_user_states_for_reset(app_name=CHAT_APP_NAME, user_id="u1")
        with pytest.raises(StaleResetClaimDomainError):
            ss_a.fence_store.reopen_gate_after_reset(
                "u1",
                operation_id=op.operation_id,
                claim_generation=1,
                worker_id="worker-A",
                lease_expires_at=chat_claim_a.lease_expires_at,
                chat_generation=chat_claim_a.chat_generation,
            )

        # Also: stale heartbeat / re-propagation cannot extend A's expired lease!
        with pytest.raises(StaleResetClaimDomainError):
            repo.renew_reset_claim(claim_a, lease_seconds=10.0)
        future_iso = ResetOrchestrator._format_utc_ms(
            datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=30)
        )
        with pytest.raises(StaleResetClaimDomainError):
            ss_a.fence_store.close_gate_for_reset(
                "u1",
                operation_id=op.operation_id,
                claim_generation=1,
                worker_id="worker-A",
                lease_expires_at=future_iso,
            )

        # Also: unpropagated Worker B CANNOT mutate chat DB before propagation succeeds!
        unpropagated_b_chat = ResetChatFenceClaim(
            operation_id=op.operation_id,
            user_id="u1",
            worker_id=cb.worker_id,
            claim_generation=cb.claim_generation,
            chat_generation=chat_claim_a.chat_generation,
            lease_expires_at=cb.lease_expires_at,
        )
        with pytest.raises(StaleResetClaimDomainError):
            with bind_chat_reset_claim(unpropagated_b_chat):
                await ss_b.delete_session(
                    app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.id
                )
        with pytest.raises(StaleResetClaimDomainError):
            with bind_chat_reset_claim(unpropagated_b_chat):
                await ss_b.delete_user_states_for_reset(app_name=CHAT_APP_NAME, user_id="u1")
        with pytest.raises(StaleResetClaimDomainError):
            ss_b.fence_store.reopen_gate_after_reset(
                "u1",
                operation_id=op.operation_id,
                claim_generation=cb.claim_generation,
                worker_id=cb.worker_id,
                lease_expires_at=cb.lease_expires_at,
            )

        # All chat rows & closed gate remain completely intact before B propagates.
        assert _count_chat_rows(chat_db, "u1") == (1, 1, 1)

        # 7) Allow B to propagate and complete recovery cleanly.
        b_allow_prop.set()
        await b_task
        assert journal.get_operation("u1", op.operation_id).status == ResetOperationStatus.COMPLETED
        assert _count_chat_rows(chat_db, "u1") == (0, 0, 0)
        assert repo.list_reports("u1") == []

        # Also verify propagating an already-expired lease or failed propagation via orchestrator fails closed!
        op2, _ = journal.create_or_get_operation("u1", "failed-prop-k")
        orch_fail = ResetOrchestrator(
            repository=repo,
            session_service=ss_a,
            chat_db_path=chat_db,
            drain_timeout_seconds=0.1,
            lease_seconds=5.0,
        )
        assert orch_fail.chat_fence_store is not None
        rec2, _ = repo.claim_reset_operation("u1", op2.operation_id, worker_id="fail-w", lease_seconds=5.0)
        claim2 = ResetOrchestrator._make_claim(rec2)
        orch_fail.chat_fence_store.close_gate_for_reset(
            "u1",
            operation_id=op2.operation_id,
            claim_generation=claim2.claim_generation,
            worker_id=claim2.worker_id,
            lease_expires_at=claim2.lease_expires_at,
        )
        # Inject propagation failure during orchestrator run -> gate stays closed, no deletion/reopen occurs.
        repo.release_reset_operation_claim(claim2)
        orig_close_chat = orch_fail.chat_fence_store.close_gate_for_reset

        def _boom_prop(*_a: Any, **_kw: Any) -> Any:
            raise sqlite3.OperationalError("simulated chat propagation failure")

        orch_fail.chat_fence_store.close_gate_for_reset = _boom_prop  # type: ignore[method-assign]
        with pytest.raises(Exception):
            await orch_fail.execute_reset(user_id="u1", idempotency_key="failed-prop-k")
        orch_fail.chat_fence_store.close_gate_for_reset = orig_close_chat  # type: ignore[method-assign]
        # Chat gate remains safely closed after failed propagation!
        with pytest.raises(MutationBlockedByResetDomainError):
            ss_a.fence_store.acquire_write_permit("u1", "after-fail-prop")

        await ss_a.close()
        await ss_b.close()

    asyncio.run(_run())


def test_transaction_started_before_expiry_rejected_at_commit_boundary(
    tmp_path: Path,
) -> None:
    """DELETE/UPDATE started inside BEGIN IMMEDIATE before expiry must roll back if expired before commit."""
    clin_db = tmp_path / "commit_clin.db"
    chat_db = tmp_path / "commit_chat.db"
    repo = ReportRepository(clin_db)
    repo.create_user("u1", "u1@example.com", "U1", "hash")

    ss = FencedSqliteSessionService(str(chat_db))
    assert ss.fence_store is not None
    journal = ResetJournalService(repo)
    op, _ = journal.create_or_get_operation("u1", "commit-exp-k")

    async def _run() -> None:
        cp = ss.fence_store.acquire_write_permit("u1", "seed", ttl_seconds=10.0)
        with bind_chat_writer_permit(cp):
            sess = await ss.create_session(
                app_name=CHAT_APP_NAME, user_id="u1", state={"user:k": "v"}
            )
            await ss.append_event(
                sess,
                Event(
                    author="user",
                    content=types.Content(role="user", parts=[types.Part(text="MUST_SURVIVE")]),
                ),
            )
        ss.fence_store.release_write_permit(cp)

        # 1) delete_session starts BEGIN IMMEDIATE & executes DELETE while lease is valid (0.25s),
        #    then pauses right before proxy.commit() until lease expires -> MUST roll back!
        rec1, _ = repo.claim_reset_operation(
            "u1", op.operation_id, worker_id="commit-w1", lease_seconds=0.25
        )
        c1 = ResetOrchestrator._make_claim(rec1)
        chat_c1 = ss.fence_store.close_gate_for_reset(
            "u1",
            operation_id=op.operation_id,
            claim_generation=c1.claim_generation,
            worker_id=c1.worker_id,
            lease_expires_at=c1.lease_expires_at,
        )

        orig_get_conn = ss._get_db_connection
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _pause_before_commit_conn() -> Any:
            async with orig_get_conn() as proxy:
                if hasattr(proxy, "commit"):
                    orig_commit = proxy.commit

                    async def _delayed_commit() -> None:
                        await asyncio.sleep(0.32)
                        await orig_commit()

                    proxy.commit = _delayed_commit
                yield proxy

        ss._get_db_connection = _pause_before_commit_conn  # type: ignore[method-assign]
        try:
            with pytest.raises(StaleResetClaimDomainError):
                with bind_chat_reset_claim(chat_c1):
                    await ss.delete_session(
                        app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.id
                    )
            assert _count_chat_rows(chat_db, "u1") == (1, 1, 1)

            # 2) Fresh claim (gen=2, 0.25s lease): delete_user_states_for_reset starts before expiry,
            #    pauses before commit until expiry -> MUST roll back user_states!
            rec2, ok2 = repo.claim_reset_operation(
                "u1", op.operation_id, worker_id="commit-w2", lease_seconds=0.25
            )
            assert ok2 is True and rec2.claim_generation == 2
            c2 = ResetOrchestrator._make_claim(rec2)
            chat_c2 = ss.fence_store.close_gate_for_reset(
                "u1",
                operation_id=op.operation_id,
                claim_generation=c2.claim_generation,
                worker_id=c2.worker_id,
                lease_expires_at=c2.lease_expires_at,
            )
            with pytest.raises(StaleResetClaimDomainError):
                with bind_chat_reset_claim(chat_c2):
                    await ss.delete_user_states_for_reset(
                        app_name=CHAT_APP_NAME, user_id="u1"
                    )
            assert _count_chat_rows(chat_db, "u1") == (1, 1, 1)
        finally:
            ss._get_db_connection = orig_get_conn  # type: ignore[method-assign]

        # 3) reopen_gate_after_reset starts UPDATE before expiry (0.25s) and expires right before commit
        #    -> commit revalidation rolls back and keeps gate closed!
        await asyncio.sleep(0.05)
        rec3, ok3 = repo.claim_reset_operation(
            "u1", op.operation_id, worker_id="commit-w3", lease_seconds=0.25
        )
        assert ok3 is True and rec3.claim_generation == 3
        c3 = ResetOrchestrator._make_claim(rec3)
        chat_c3 = ss.fence_store.close_gate_for_reset(
            "u1",
            operation_id=op.operation_id,
            claim_generation=c3.claim_generation,
            worker_id=c3.worker_id,
            lease_expires_at=c3.lease_expires_at,
        )
        orig_recheck = ss.fence_store._recheck_lease_before_commit
        calls = 0

        def _sleep_on_reopen_recheck(conn: sqlite3.Connection, expiry: str) -> None:
            nonlocal calls
            calls += 1
            import time

            time.sleep(0.32)
            orig_recheck(conn, expiry)

        ss.fence_store._recheck_lease_before_commit = _sleep_on_reopen_recheck  # type: ignore[method-assign]
        try:
            with pytest.raises(StaleResetClaimDomainError):
                ss.fence_store.reopen_gate_after_reset(
                    "u1",
                    operation_id=op.operation_id,
                    claim_generation=c3.claim_generation,
                    worker_id=c3.worker_id,
                    lease_expires_at=chat_c3.lease_expires_at,
                    chat_generation=chat_c3.chat_generation,
                )
        finally:
            ss.fence_store._recheck_lease_before_commit = orig_recheck  # type: ignore[method-assign]
        assert calls == 1
        # Gate must still be closed!
        with pytest.raises(MutationBlockedByResetDomainError):
            ss.fence_store.acquire_write_permit("u1", "must-still-be-closed")

        # 4) Recovery with fresh claim finishes cleanly and reopens gate.
        rec4, ok4 = repo.claim_reset_operation(
            "u1", op.operation_id, worker_id="commit-w4", lease_seconds=10.0
        )
        assert ok4 is True and rec4.claim_generation == 4
        repo.release_reset_operation_claim(ResetOrchestrator._make_claim(rec4))
        orch = ResetOrchestrator(
            repository=repo,
            session_service=ss,
            chat_db_path=chat_db,
            drain_timeout_seconds=0.1,
            lease_seconds=5.0,
        )
        done = await orch.retry_operation(user_id="u1", operation_id=op.operation_id)
        assert done.reset_completed is True
        assert _count_chat_rows(chat_db, "u1") == (0, 0, 0)
        # Gate reopened cleanly!
        p_ok = ss.fence_store.acquire_write_permit("u1", "post-recover-ok")
        ss.fence_store.release_write_permit(p_ok)
        await ss.close()

    asyncio.run(_run())

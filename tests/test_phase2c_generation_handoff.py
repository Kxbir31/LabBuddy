"""Deterministic regression tests for Phase 2C generation-based reset ownership handoff."""

from __future__ import annotations

import asyncio
import datetime
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any

import pytest
from google.adk.events import Event
from google.genai import types

from agents.adk_sessions import (
    FencedSqliteSessionService,
    bind_chat_reset_claim,
    bind_chat_writer_permit,
)
from agents.chat_fence import ChatFenceStore
from agents.longitudinal_chat_agent import CHAT_APP_NAME
from database.connection import open_connection
from database.migrations import ensure_schema_and_migrate
from database.models import (
    DateSource,
    ResetChatFenceClaim,
    ResetCompletionAuthorization,
    ResetOperationPhase,
    ResetOperationStatus,
    ResetOwnershipState,
    ResetWorkerClaim,
)
from database.repository import ReportRepository
from database.schema import SCHEMA_VERSION, V6_DDL_STATEMENTS
from services.application.reset_journal_service import ResetJournalService
from services.application.reset_orchestrator import ResetOrchestrator
from services.errors import StaleMutationPermitDomainError, StaleResetClaimDomainError
from services.result_schemas import (
    ExtractionMethod,
    ParsedRange,
    ParsedResult,
    ParseOutcome,
    ParseStatus,
    RangeType,
    ResultStatus,
    SourceInfo,
)
from services.schemas import IngestedReport, LabeledDate, ReportMetadata


class _FakeClock:
    """Thread-safe injectable UTC clock for deterministic tests."""

    def __init__(self, initial: datetime.datetime | None = None) -> None:
        self._lock = threading.Lock()
        self._now = initial or datetime.datetime(
            2026, 7, 1, 12, 0, 0, tzinfo=datetime.timezone.utc
        )

    def __call__(self) -> datetime.datetime:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> datetime.datetime:
        with self._lock:
            self._now = self._now + datetime.timedelta(seconds=seconds)
            return self._now

    def rollback(self, seconds: float) -> datetime.datetime:
        with self._lock:
            self._now = self._now - datetime.timedelta(seconds=seconds)
            return self._now


def _seed_user_report(repo: ReportRepository, user_id: str, email: str) -> None:
    repo.create_user(user_id, email, f"User {user_id}", "hash")
    repo.create_session(
        f"tok-keep-{user_id}",
        user_id,
        datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1),
    )
    ingested = IngestedReport(
        file_name="lab.pdf",
        file_hash=f"hash-{user_id}-{uuid.uuid4().hex[:8]}",
        page_texts=["Acme Labs"],
        raw_rows=[],
        metadata=ReportMetadata(
            report_date=LabeledDate(
                value=datetime.date(2026, 6, 1),
                label="Report Date",
                is_ambiguous=False,
            ),
            lab_name="Acme Labs",
            page_count=1,
        ),
    )
    parse_outcome = ParseOutcome(
        results=[
            ParsedResult(
                original_name="Hemoglobin",
                test_id="CBC_HEMOGLOBIN",
                canonical_name="Hemoglobin",
                value=13.8,
                value_text="13.8",
                unit="g/dL",
                unit_normalized="g/dL",
                value_canonical=13.8,
                reference=ParsedRange(
                    low=12.0,
                    high=16.0,
                    range_type=RangeType.TWO_SIDED,
                    original_text="12.0 - 16.0",
                ),
                ref_low_canonical=12.0,
                ref_high_canonical=16.0,
                status=ResultStatus.NORMAL,
                parse_status=ParseStatus.VERIFIED,
                review_reasons=[],
                source=SourceInfo(
                    page_number=1,
                    position=1,
                    method=ExtractionMethod.TABLE,
                    raw_text="Hemoglobin 13.8 g/dL",
                ),
            )
        ],
        unparsed_rows=[],
    )
    repo.save_report(
        user_id,
        ingested,
        parse_outcome,
        datetime.date(2026, 6, 1),
        DateSource.PARSED,
        rebuild_memory=True,
    )


async def _seed_chat_session(
    ss: FencedSqliteSessionService, user_id: str, text: str = "seeded-turn"
) -> str:
    assert ss.fence_store is not None
    cp = ss.fence_store.acquire_write_permit(user_id, "seed-chat", ttl_seconds=30.0)
    with bind_chat_writer_permit(cp):
        sess = await ss.create_session(
            app_name=CHAT_APP_NAME, user_id=user_id, state={"user:pref": "metric"}
        )
        await ss.append_event(
            sess,
            Event(
                author="user",
                content=types.Content(role="user", parts=[types.Part(text=text)]),
            ),
        )
    ss.fence_store.release_write_permit(cp)
    return sess.id


def _count_chat_rows(chat_db: Path, user_id: str) -> tuple[int, int, int]:
    conn = sqlite3.connect(str(chat_db))
    try:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        s_cnt = (
            conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE user_id = ?", (user_id,)
            ).fetchone()[0]
            if "sessions" in tables
            else 0
        )
        e_cnt = (
            conn.execute(
                "SELECT COUNT(*) FROM events WHERE user_id = ?", (user_id,)
            ).fetchone()[0]
            if "events" in tables
            else 0
        )
        u_cnt = (
            conn.execute(
                "SELECT COUNT(*) FROM user_states WHERE user_id = ?", (user_id,)
            ).fetchone()[0]
            if "user_states" in tables
            else 0
        )
        return s_cnt, e_cnt, u_cnt
    finally:
        conn.close()


def _read_chat_gate(chat_db: Path, user_id: str) -> dict[str, Any]:
    conn = sqlite3.connect(str(chat_db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM chat_user_gates WHERE user_id = ?", (user_id,)
        ).fetchone()
        assert row is not None
        return dict(row)
    finally:
        conn.close()


def test_two_phase_handoff_revocation_and_clock_rollback_immunity(
    tmp_path: Path,
) -> None:
    """Covers requirements 1-7:

    1. B reserves takeover (Stage A) while A owns operation.
    2. Pause B before chat revocation (Stage B); A cannot transition, mutate gates,
       delete clinical data, renew, or complete.
    3. Simulate clock rollback during pending handoff.
    4. Stale A cannot reopen chat gate.
    5. Complete Stage B chat revocation; A's generation stays rejected even with
       rolled-back clock.
    6. B cannot perform chat deletion while Stage B is REVOKED before Stage D activation.
    7. Complete Stage C & Stage D; B finishes recovery cleanly.
    """
    clin_db = tmp_path / "clin_handoff.db"
    chat_db = tmp_path / "chat_handoff.db"
    clock = _FakeClock()

    repo = ReportRepository(clin_db, clock=clock)
    _seed_user_report(repo, "u1", "u1@example.com")
    ss = FencedSqliteSessionService(
        str(chat_db),
        clinical_verifier=repo.verify_completion_authorization,
        activation_verifier=repo.verify_activation_authorization,
    )
    assert ss.fence_store is not None
    fence = ChatFenceStore(
        chat_db,
        clock=clock,
        clinical_verifier=repo.verify_completion_authorization,
        activation_verifier=repo.verify_activation_authorization,
    )

    journal = ResetJournalService(repo)
    op, _ = journal.create_or_get_operation("u1", "handoff-items-1-7")

    async def _run() -> None:
        sess_id = await _seed_chat_session(ss, "u1", "history-item")

        # Worker A completes full 4-stage acquisition (gen=1, lease=10s).
        r_a, ok_a = repo.reserve_reset_takeover(
            "u1", op.operation_id, worker_id="wA", lease_seconds=10.0
        )
        assert ok_a is True
        assert r_a.ownership_state == ResetOwnershipState.TAKEOVER_PENDING
        assert r_a.claim_generation == 1
        assert r_a.pending_worker_id == "wA"

        _cg_a, rfg_a = fence.revoke_chat_reset_ownership(
            "u1",
            operation_id=op.operation_id,
            reserved_generation=r_a.claim_generation,
            pending_worker_id="wA",
        )
        act_a = repo.activate_reset_takeover(
            "u1",
            op.operation_id,
            worker_id="wA",
            claim_generation=r_a.claim_generation,
            lease_seconds=10.0,
        )
        assert act_a.ownership_state == ResetOwnershipState.ACTIVE
        claim_a = ResetOrchestrator._make_claim(act_a)
        chat_claim_a = fence.activate_chat_reset_ownership(
            "u1",
            operation_id=op.operation_id,
            claim_generation=claim_a.claim_generation,
            worker_id="wA",
            expected_reset_fence_generation=rfg_a,
            lease_expires_at=claim_a.lease_expires_at,
            activation_auth=repo.make_activation_authorization(act_a),
        )
        assert chat_claim_a.claim_generation == 1

        # Move past A's lease so takeover becomes eligible, then execute Stage A for B.
        clock.advance(15.0)
        # Keep a snapshot of A's un-expired timestamp just to verify rollback never helps.
        r_b, ok_b = repo.reserve_reset_takeover(
            "u1", op.operation_id, worker_id="wB", lease_seconds=20.0
        )
        assert ok_b is True
        assert r_b.ownership_state == ResetOwnershipState.TAKEOVER_PENDING
        assert r_b.worker_id is None
        assert r_b.claim_generation == 2
        assert r_b.pending_worker_id == "wB"
        assert r_b.pending_claim_generation == 2

        # Stage B has NOT executed yet; verify A's clinical authority is already dead
        # AND simulate severe clock rollback (-600s, far before A's original lease expiry!).
        clock.rollback(600.0)

        # (2) A cannot transition, close/reopen clinical gate, renew, or delete clinical data.
        with pytest.raises(StaleResetClaimDomainError):
            journal.transition_operation(
                "u1",
                op.operation_id,
                ResetOperationStatus.CHAT_DELETE_PENDING,
                claim=claim_a,
            )
        with pytest.raises(StaleResetClaimDomainError):
            repo.close_mutation_gate("u1", op.operation_id, claim=claim_a)
        with pytest.raises(StaleResetClaimDomainError):
            journal.transition_operation(
                "u1",
                op.operation_id,
                ResetOperationStatus.COMPLETED,
                claim=claim_a,
            )
        with pytest.raises(StaleResetClaimDomainError):
            repo.renew_reset_claim(claim_a, lease_seconds=30.0)
        with pytest.raises(StaleResetClaimDomainError):
            repo.delete_all_user_data(
                "u1", operation_id=op.operation_id, claim=claim_a
            )
        assert len(repo.list_reports("u1")) == 1

        # (4) Stale A cannot reopen chat gate (neither directly nor with forged/stale auth).
        forged_auth = ResetCompletionAuthorization(
            operation_id=op.operation_id,
            user_id="u1",
            claim_generation=claim_a.claim_generation,
            worker_id="wA",
            completion_token=uuid.uuid4().hex,
        )
        with pytest.raises(StaleResetClaimDomainError):
            fence.reopen_gate_after_reset(forged_auth)
        assert _read_chat_gate(chat_db, "u1")["admission_closed"] == 1

        # (5) Complete Stage B chat revocation (still under rolled-back clock!).
        cg_b, rfg_b = fence.revoke_chat_reset_ownership(
            "u1",
            operation_id=op.operation_id,
            reserved_generation=r_b.claim_generation,
            pending_worker_id="wB",
        )
        gate_after_b = _read_chat_gate(chat_db, "u1")
        assert gate_after_b["admission_closed"] == 1
        assert gate_after_b["active_reset_state"] == "REVOKED"
        assert gate_after_b["active_reset_worker_id"] is None
        assert gate_after_b["pending_reset_worker_id"] == "wB"
        assert gate_after_b["reset_fence_generation"] == rfg_b

        # A's old chat claim is permanently rejected (even with rolled-back clock).
        with pytest.raises(StaleResetClaimDomainError):
            with bind_chat_reset_claim(chat_claim_a):
                await ss.delete_session(
                    app_name=CHAT_APP_NAME, user_id="u1", session_id=sess_id
                )
        with pytest.raises(StaleResetClaimDomainError):
            with bind_chat_reset_claim(chat_claim_a):
                await ss.delete_user_states_for_reset(
                    app_name=CHAT_APP_NAME, user_id="u1"
                )

        # (6) B ALSO cannot delete chat sessions or user_states before Stage D activation!
        premature_b_claim = ResetChatFenceClaim(
            operation_id=op.operation_id,
            user_id="u1",
            worker_id="wB",
            claim_generation=r_b.claim_generation,
            chat_generation=cg_b,
            reset_fence_generation=rfg_b,
            lease_expires_at="2099-01-01T00:00:00.000+00:00",
        )
        with pytest.raises(StaleResetClaimDomainError):
            with bind_chat_reset_claim(premature_b_claim):
                await ss.delete_session(
                    app_name=CHAT_APP_NAME, user_id="u1", session_id=sess_id
                )
        with pytest.raises(StaleResetClaimDomainError):
            with bind_chat_reset_claim(premature_b_claim):
                await ss.delete_user_states_for_reset(
                    app_name=CHAT_APP_NAME, user_id="u1"
                )
        assert _count_chat_rows(chat_db, "u1") == (1, 1, 1)

        # (7) Advance clock only slightly (or keep as-is); Stage C -> Stage D completes cleanly for B.
        act_b = repo.activate_reset_takeover(
            "u1",
            op.operation_id,
            worker_id="wB",
            claim_generation=r_b.claim_generation,
            lease_seconds=30.0,
        )
        assert act_b.ownership_state == ResetOwnershipState.ACTIVE
        assert act_b.worker_id == "wB"
        claim_b = ResetOrchestrator._make_claim(act_b)
        chat_claim_b = fence.activate_chat_reset_ownership(
            "u1",
            operation_id=op.operation_id,
            claim_generation=claim_b.claim_generation,
            worker_id="wB",
            expected_reset_fence_generation=rfg_b,
            lease_expires_at=claim_b.lease_expires_at,
            activation_auth=repo.make_activation_authorization(act_b),
        )
        assert chat_claim_b.reset_fence_generation > rfg_b

        # Verify clinical & chat reset succeeds under B via orchestrator recovery.
        repo.release_reset_operation_claim(claim_b)
        orch_b = ResetOrchestrator(
            repository=repo,
            session_service=ss,
            chat_db_path=chat_db,
            worker_id="wB",
            lease_seconds=30.0,
            clock=clock,
        )
        res = await orch_b.retry_operation(user_id="u1", operation_id=op.operation_id)
        assert res.reset_completed is True
        assert res.status == "COMPLETED"
        assert repo.list_reports("u1") == []
        assert _count_chat_rows(chat_db, "u1") == (0, 0, 0)
        assert _read_chat_gate(chat_db, "u1")["admission_closed"] == 0
        await ss.close()

    asyncio.run(_run())


@pytest.mark.parametrize(
    "crash_stage",
    [
        "after_stage_a",
        "after_stage_b",
        "after_stage_c",
        "after_stage_d",
        "after_chat_delete",
        "after_clinical_delete",
        "after_completion",
    ],
)
def test_crash_and_restart_recovery_after_every_handoff_stage(
    tmp_path: Path, crash_stage: str
) -> None:
    """Requirement 8: Simulate crash and fresh worker startup recovery after every stage."""
    clin_db = tmp_path / f"crash_{crash_stage}_clin.db"
    chat_db = tmp_path / f"crash_{crash_stage}_chat.db"
    clock = _FakeClock()

    repo1 = ReportRepository(clin_db, clock=clock)
    _seed_user_report(repo1, "u1", "u1@example.com")
    ss1 = FencedSqliteSessionService(
        str(chat_db),
        clinical_verifier=repo1.verify_completion_authorization,
        activation_verifier=repo1.verify_activation_authorization,
    )
    assert ss1.fence_store is not None
    journal1 = ResetJournalService(repo1)
    op, _ = journal1.create_or_get_operation("u1", f"crash-{crash_stage}")

    async def _setup_and_recover() -> None:
        sess_id = await _seed_chat_session(ss1, "u1", f"turn-{crash_stage}")
        fence1 = ss1.fence_store
        assert fence1 is not None

        # Stage A: reserve takeover for crashed worker w1 (short lease 5s).
        r1, ok1 = repo1.reserve_reset_takeover(
            "u1", op.operation_id, worker_id="w1", lease_seconds=5.0
        )
        assert ok1 is True

        if crash_stage != "after_stage_a":
            cg1, rfg1 = fence1.revoke_chat_reset_ownership(
                "u1",
                operation_id=op.operation_id,
                reserved_generation=r1.claim_generation,
                pending_worker_id="w1",
            )
            if crash_stage != "after_stage_b":
                act1 = repo1.activate_reset_takeover(
                    "u1",
                    op.operation_id,
                    worker_id="w1",
                    claim_generation=r1.claim_generation,
                    lease_seconds=5.0,
                )
                c1 = ResetOrchestrator._make_claim(act1)
                repo1.close_mutation_gate("u1", op.operation_id, claim=c1)
                if crash_stage != "after_stage_c":
                    chat_c1 = fence1.activate_chat_reset_ownership(
                        "u1",
                        operation_id=op.operation_id,
                        claim_generation=c1.claim_generation,
                        worker_id="w1",
                        expected_reset_fence_generation=rfg1,
                        lease_expires_at=c1.lease_expires_at,
                        activation_auth=repo1.make_activation_authorization(act1),
                    )
                    if crash_stage in {
                        "after_chat_delete",
                        "after_clinical_delete",
                        "after_completion",
                    }:
                        journal1.transition_operation(
                            "u1",
                            op.operation_id,
                            ResetOperationStatus.CHAT_DELETE_PENDING,
                            claim=c1,
                        )
                        with bind_chat_reset_claim(chat_c1):
                            await ss1.delete_session(
                                app_name=CHAT_APP_NAME, user_id="u1", session_id=sess_id
                            )
                            await ss1.delete_user_states_for_reset(
                                app_name=CHAT_APP_NAME, user_id="u1"
                            )
                        journal1.transition_operation(
                            "u1",
                            op.operation_id,
                            ResetOperationStatus.CLINICAL_DELETE_PENDING,
                            claim=c1,
                        )
                    if crash_stage in {"after_clinical_delete", "after_completion"}:
                        comp_auth = repo1.delete_all_user_data(
                            "u1",
                            operation_id=op.operation_id,
                            claim=c1,
                            finalize=(crash_stage == "after_completion"),
                        )
                        assert comp_auth is not None
                        if crash_stage == "after_completion":
                            fence1.reopen_gate_after_reset(
                                comp_auth,
                                chat_generation=cg1,
                                reset_fence_generation=chat_c1.reset_fence_generation,
                            )

        await ss1.close()

        # Simulate process restart: clock advances past w1's 5s lease, fresh repo2/ss2/orch2 recover.
        clock.advance(10.0)
        repo2 = ReportRepository(clin_db, clock=clock)
        ss2 = FencedSqliteSessionService(
            str(chat_db),
            clinical_verifier=repo2.verify_completion_authorization,
            activation_verifier=repo2.verify_activation_authorization,
        )
        orch2 = ResetOrchestrator(
            repository=repo2,
            session_service=ss2,
            chat_db_path=chat_db,
            worker_id="recovery-worker-2",
            lease_seconds=30.0,
            clock=clock,
        )
        recovered = await orch2.recover_incomplete_operations(drain_timeout_seconds=0.1)

        final_op = ResetJournalService(repo2).get_operation("u1", op.operation_id)
        assert final_op.status == ResetOperationStatus.COMPLETED
        assert final_op.phase == ResetOperationPhase.COMPLETED
        assert final_op.completion_token is not None
        assert repo2.list_reports("u1") == []
        assert _count_chat_rows(chat_db, "u1") == (0, 0, 0)
        assert _read_chat_gate(chat_db, "u1")["admission_closed"] == 0
        if crash_stage != "after_completion":
            assert op.operation_id in recovered

        # Normal clinical & chat writes must work again once reset completed.
        permit = repo2.acquire_mutation_permit(
            "u1", "post_reset_check", worker_id="recovery-check", ttl_seconds=10.0
        )
        repo2.release_mutation_permit(permit)
        with open_connection(clin_db) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM users WHERE id = ?", ("u1",)
            ).fetchone()
            assert int(row["cnt"]) == 1
            gate_row = conn.execute(
                "SELECT admission_closed FROM user_mutation_gates WHERE user_id = ?",
                ("u1",),
            ).fetchone()
            assert gate_row is None or int(gate_row["admission_closed"]) == 0
        await ss2.close()

    asyncio.run(_setup_and_recover())


def test_concurrent_takeover_attempts_single_winner_monotonic_generations(
    tmp_path: Path,
) -> None:
    """Requirement 9: Multiple concurrent workers attempting takeover produce strictly monotonic generations and a single winner."""
    clin_db = tmp_path / "conc_takeover_clin.db"
    chat_db = tmp_path / "conc_takeover_chat.db"
    clock = _FakeClock()

    repo = ReportRepository(clin_db, clock=clock)
    _seed_user_report(repo, "u1", "u1@example.com")
    ss = FencedSqliteSessionService(
        str(chat_db),
        clinical_verifier=repo.verify_completion_authorization,
        activation_verifier=repo.verify_activation_authorization,
    )
    assert ss.fence_store is not None
    journal = ResetJournalService(repo)
    op, _ = journal.create_or_get_operation("u1", "conc-takeover-k")

    # Worker w0 holds expired active claim (gen=1).
    r0, _ = repo.reserve_reset_takeover(
        "u1", op.operation_id, worker_id="w0", lease_seconds=5.0
    )
    _cg0, rfg0 = ss.fence_store.revoke_chat_reset_ownership(
        "u1",
        operation_id=op.operation_id,
        reserved_generation=r0.claim_generation,
        pending_worker_id="w0",
    )
    act0 = repo.activate_reset_takeover(
        "u1",
        op.operation_id,
        worker_id="w0",
        claim_generation=r0.claim_generation,
        lease_seconds=5.0,
    )
    ss.fence_store.activate_chat_reset_ownership(
        "u1",
        operation_id=op.operation_id,
        claim_generation=act0.claim_generation,
        worker_id="w0",
        expected_reset_fence_generation=rfg0,
        lease_expires_at="2099-01-01T00:00:00.000+00:00",
        activation_auth=repo.make_activation_authorization(act0),
    )
    clock.advance(10.0)

    barrier = threading.Barrier(4)
    results: list[tuple[str, bool, int]] = []
    res_lock = threading.Lock()

    def _contender(wid: str) -> None:
        r_local = ReportRepository(clin_db, clock=clock)
        barrier.wait(timeout=5.0)
        rec, ok = r_local.reserve_reset_takeover(
            "u1", op.operation_id, worker_id=wid, lease_seconds=30.0
        )
        with res_lock:
            results.append((wid, ok, rec.claim_generation))

    threads = [
        threading.Thread(target=_contender, args=(f"contender-{i}",))
        for i in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    winners = [item for item in results if item[1] is True]
    assert len(winners) == 1
    winner_wid, _, winner_gen = winners[0]
    assert winner_gen == 2

    # Losers cannot complete Stage C or hijack chat activation under the winner's generation.
    for wid, ok, _ in results:
        if not ok:
            with pytest.raises(StaleResetClaimDomainError):
                repo.activate_reset_takeover(
                    "u1",
                    op.operation_id,
                    worker_id=wid,
                    claim_generation=winner_gen,
                    lease_seconds=30.0,
                )

    # Winner completes Stage B -> C -> D and full reset.
    _cg_w, rfg_w = ss.fence_store.revoke_chat_reset_ownership(
        "u1",
        operation_id=op.operation_id,
        reserved_generation=winner_gen,
        pending_worker_id=winner_wid,
    )
    # A loser trying Stage B with the same reserved_generation for a wrong pending_worker_id fails!
    with pytest.raises(StaleResetClaimDomainError):
        ss.fence_store.revoke_chat_reset_ownership(
            "u1",
            operation_id=op.operation_id,
            reserved_generation=winner_gen,
            pending_worker_id="contender-wrong",
        )
    # Re-activating winner claim in clinical DB succeeds.
    act_w = repo.activate_reset_takeover(
        "u1",
        op.operation_id,
        worker_id=winner_wid,
        claim_generation=winner_gen,
        lease_seconds=30.0,
    )
    chat_w = ss.fence_store.activate_chat_reset_ownership(
        "u1",
        operation_id=op.operation_id,
        claim_generation=act_w.claim_generation,
        worker_id=winner_wid,
        expected_reset_fence_generation=rfg_w,
        lease_expires_at="2099-01-01T00:00:00.000+00:00",
        activation_auth=repo.make_activation_authorization(act_w),
    )
    assert chat_w.worker_id == winner_wid
    assert chat_w.claim_generation == 2

    asyncio.run(ss.close())


def test_stale_heartbeat_stale_gate_reopen_and_completed_operation_cannot_reopen(
    tmp_path: Path,
) -> None:
    """Requirements 10 & 11: Stale heartbeats, stale reopen attempts, and completed operation protection."""
    clin_db = tmp_path / "stale_complete_clin.db"
    chat_db = tmp_path / "stale_complete_chat.db"
    clock = _FakeClock()

    repo = ReportRepository(clin_db, clock=clock)
    _seed_user_report(repo, "u1", "u1@example.com")
    ss = FencedSqliteSessionService(
        str(chat_db),
        clinical_verifier=repo.verify_completion_authorization,
        activation_verifier=repo.verify_activation_authorization,
    )
    assert ss.fence_store is not None
    journal = ResetJournalService(repo)
    op, _ = journal.create_or_get_operation("u1", "stale-complete-k")

    async def _run() -> None:
        await _seed_chat_session(ss, "u1", "to-delete")

        # Worker A acquires gen=1.
        r1, _ = repo.reserve_reset_takeover(
            "u1", op.operation_id, worker_id="wA", lease_seconds=5.0
        )
        _cg1, rfg1 = ss.fence_store.revoke_chat_reset_ownership(
            "u1",
            operation_id=op.operation_id,
            reserved_generation=r1.claim_generation,
            pending_worker_id="wA",
        )
        act1 = repo.activate_reset_takeover(
            "u1",
            op.operation_id,
            worker_id="wA",
            claim_generation=r1.claim_generation,
            lease_seconds=5.0,
        )
        claim_a = ResetOrchestrator._make_claim(act1)
        ss.fence_store.activate_chat_reset_ownership(
            "u1",
            operation_id=op.operation_id,
            claim_generation=claim_a.claim_generation,
            worker_id="wA",
            expected_reset_fence_generation=rfg1,
            lease_expires_at=claim_a.lease_expires_at,
            activation_auth=repo.make_activation_authorization(act1),
        )

        # Advance clock -> B reserves takeover (gen=2) and runs full reset to completion.
        clock.advance(10.0)
        orch_b = ResetOrchestrator(
            repository=repo,
            session_service=ss,
            chat_db_path=chat_db,
            worker_id="wB",
            lease_seconds=30.0,
            clock=clock,
        )
        res = await orch_b.retry_operation(user_id="u1", operation_id=op.operation_id)
        assert res.reset_completed is True

        # Requirement 10: Roll clock back; A's stale heartbeat, release, and gate-reopen fail.
        clock.rollback(500.0)
        with pytest.raises(StaleResetClaimDomainError):
            repo.renew_reset_claim(claim_a, lease_seconds=60.0)
        assert repo.release_reset_operation_claim(claim_a) is False

        stale_auth_a = ResetCompletionAuthorization(
            operation_id=op.operation_id,
            user_id="u1",
            claim_generation=1,
            worker_id="wA",
            completion_token="wrong-token",
        )
        assert repo.verify_completion_authorization(stale_auth_a) is False
        with pytest.raises(StaleResetClaimDomainError):
            ss.fence_store.reopen_gate_after_reset(stale_auth_a)

        # Requirement 11: Even holding the genuine completion token, once COMPLETED & gate reopened,
        # stale worker A cannot re-claim or reopen/mutate anything against the completed operation.
        real_auth = repo.get_completion_authorization("u1", op.operation_id)
        assert real_auth is not None
        assert real_auth.claim_generation == 2
        assert repo.verify_completion_authorization(real_auth) is True

        # Attempting reopen again when gate is not owned/active for that op raises stale error
        # (unless reconciling an actually closed gate).
        with pytest.raises(StaleResetClaimDomainError):
            ss.fence_store.reopen_gate_after_reset(real_auth)

        # Re-claiming a COMPLETED operation returns (completed_record, False) — never reopens it.
        r_reclaim, ok_reclaim = repo.reserve_reset_takeover(
            "u1", op.operation_id, worker_id="wA", lease_seconds=30.0
        )
        assert ok_reclaim is False
        assert r_reclaim.status == ResetOperationStatus.COMPLETED

        with pytest.raises(StaleResetClaimDomainError):
            repo.activate_reset_takeover(
                "u1", op.operation_id, worker_id="wA", claim_generation=1, lease_seconds=30.0
            )
        with pytest.raises(StaleResetClaimDomainError):
            repo.close_mutation_gate("u1", op.operation_id, claim=claim_a)

        # A cannot reopen clinical gate or re-run completion even using stale claim B after completion.
        stale_claim_b = ResetWorkerClaim(
            operation_id=op.operation_id,
            user_id="u1",
            worker_id="wB",
            claim_generation=2,
            lease_expires_at="2099-01-01T00:00:00.000+00:00",
        )
        with pytest.raises(StaleResetClaimDomainError):
            repo.delete_all_user_data("u1", operation_id=op.operation_id, claim=stale_claim_b)
        with pytest.raises(StaleResetClaimDomainError):
            repo.close_mutation_gate("u1", op.operation_id, claim=stale_claim_b)

        await ss.close()

    asyncio.run(_run())


def test_v6_to_v7_migration_preserves_existing_reset_operations(tmp_path: Path) -> None:
    """Upgrade an existing v6 database to v7 and map existing worker claims to ownership_state."""
    db_path = tmp_path / "upgrade_v6_v7.db"
    with open_connection(db_path) as conn:
        with conn:
            for stmt in V6_DDL_STATEMENTS:
                conn.execute(stmt)
            conn.execute(
                "INSERT INTO users (id, email, full_name, password_hash, created_at) "
                "VALUES ('u1', 'u1@example.com', 'U1', 'h', '2026-07-01T00:00:00+00:00')"
            )
            conn.execute(
                "INSERT INTO user_reset_operations ("
                "  operation_id, user_id, idempotency_key, status, phase, attempt_count,"
                "  worker_id, claim_generation, lease_expires_at, created_at, updated_at"
                ") VALUES ("
                "  'op-active', 'u1', 'k1', 'CHAT_DELETE_PENDING', 'CHAT_DELETE', 1,"
                "  'w1', 3, '2026-07-01T12:05:00+00:00', '2026-07-01T12:00:00+00:00', '2026-07-01T12:00:00+00:00'"
                ")"
            )
            conn.execute("PRAGMA user_version = 6;")

    report = ensure_schema_and_migrate(db_path)
    assert report.from_version == 6
    assert report.to_version == SCHEMA_VERSION == 8

    with open_connection(db_path) as conn:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 8
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        row = conn.execute(
            "SELECT ownership_state, pending_worker_id, pending_claim_generation, completion_token "
            "FROM user_reset_operations WHERE operation_id = 'op-active'"
        ).fetchone()
        assert row is not None
        assert row["ownership_state"] == "ACTIVE"
        assert row["pending_worker_id"] is None
        assert row["pending_claim_generation"] is None
        assert row["completion_token"] is None

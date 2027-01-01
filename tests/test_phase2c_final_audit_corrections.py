"""Deterministic regression tests for Phase 2C final audit corrections."""

from __future__ import annotations

import asyncio
import datetime
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agents.adk_sessions import FencedSqliteSessionService, bind_chat_writer_permit
from agents.chat_fence import ChatFenceStore
from agents.longitudinal_chat_agent import CHAT_APP_NAME
from app.config import AppSettings
from app.main import create_app
from database.connection import open_connection
from database.migrations import ensure_schema_and_migrate
from database.models import (
    DateSource,
    ExplanationNoteCreate,
    ReportExplanationCreate,
    ResetActivationAuthorization,
    ResetOperationPhase,
    ResetOperationStatus,
    ResetOwnershipState,
)
from database.models import TestProfile as DerivedTestProfile
from database.repository import ReportRepository
from database.schema import SCHEMA_VERSION, V7_DDL_STATEMENTS
from services.application.analytics_service import AnalyticsService
from services.application.reset_journal_service import ResetJournalService
from services.application.reset_orchestrator import ResetOrchestrator
from services.errors import (
    MutationBlockedByResetDomainError,
    StaleMutationPermitDomainError,
    StaleResetClaimDomainError,
)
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
    """Thread-safe injectable UTC clock."""

    def __init__(self, initial: datetime.datetime | None = None) -> None:
        self._lock = threading.Lock()
        self._now = initial or datetime.datetime(
            2026, 8, 1, 12, 0, 0, tzinfo=datetime.timezone.utc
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


def _seed_user_with_two_reports(
    repo: ReportRepository, user_id: str, email: str, *, rebuild_memory: bool = True
) -> tuple[int, int]:
    if repo.get_user_by_id(user_id) is None:
        repo.create_user(user_id, email, f"User {user_id}", "hash")

    def _make_rep(tag: str, dt: datetime.date, val: float, status: ResultStatus) -> int:
        ing = IngestedReport(
            file_name=f"{tag}.pdf",
            file_hash=f"h-{user_id}-{tag}-{uuid.uuid4().hex[:8]}",
            page_texts=["Acme Lab"],
            raw_rows=[],
            metadata=ReportMetadata(
                report_date=LabeledDate(value=dt, label="Report Date", is_ambiguous=False),
                lab_name="Acme Lab",
                page_count=1,
            ),
        )
        out = ParseOutcome(
            results=[
                ParsedResult(
                    original_name="Hemoglobin",
                    test_id="CBC_HEMOGLOBIN",
                    canonical_name="Hemoglobin",
                    value=val,
                    value_text=str(val),
                    unit="g/dL",
                    unit_normalized="g/dL",
                    value_canonical=val,
                    reference=ParsedRange(
                        low=13.0, high=17.0, range_type=RangeType.TWO_SIDED, original_text="13.0 - 17.0"
                    ),
                    ref_low_canonical=13.0,
                    ref_high_canonical=17.0,
                    status=status,
                    parse_status=ParseStatus.VERIFIED,
                    review_reasons=[],
                    source=SourceInfo(
                        page_number=1,
                        position=1,
                        method=ExtractionMethod.TABLE,
                        raw_text=f"Hb {val}",
                    ),
                )
            ],
            unparsed_rows=[],
        )
        return repo.save_report(
            user_id, ing, out, dt, DateSource.PARSED, rebuild_memory=rebuild_memory
        )

    r1 = _make_rep("r1", datetime.date(2026, 6, 1), 12.2, ResultStatus.LOW)
    r2 = _make_rep("r2", datetime.date(2026, 7, 1), 11.8, ResultStatus.LOW)
    return r1, r2


def _read_chat_gate(chat_db: Path, user_id: str) -> dict[str, Any]:
    conn = sqlite3.connect(str(chat_db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM chat_user_gates WHERE user_id = ?;", (user_id,)
        ).fetchone()
        assert row is not None
        return dict(row)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. Ownership: Expired Pending Activation & Cross-DB Stage D Racing
# ---------------------------------------------------------------------------


def test_expired_pending_takeover_rejected_by_stage_c_and_never_extended(
    tmp_path: Path,
) -> None:
    """Expired Stage A reservation cannot be activated or given a fresh lease in Stage C."""
    clin_db = tmp_path / "exp_stage_c.db"
    chat_db = tmp_path / "exp_stage_c_chat.db"
    clock = _FakeClock()

    repo = ReportRepository(clin_db, clock=clock)
    _seed_user_with_two_reports(repo, "u1", "u1@example.com")
    fence = ChatFenceStore(
        chat_db,
        clock=clock,
        clinical_verifier=repo.verify_completion_authorization,
        activation_verifier=repo.verify_activation_authorization,
    )
    op, _ = ResetJournalService(repo).create_or_get_operation("u1", "exp-stage-c")

    # Worker A reserves Stage A (5s lease) and revokes Stage B.
    r_a, ok_a = repo.reserve_reset_takeover(
        "u1", op.operation_id, worker_id="wA", lease_seconds=5.0
    )
    assert ok_a is True
    assert r_a.ownership_state == ResetOwnershipState.TAKEOVER_PENDING
    original_pending_lease = r_a.lease_expires_at
    assert original_pending_lease is not None

    _cg, _rfg = fence.revoke_chat_reset_ownership(
        "u1",
        operation_id=op.operation_id,
        reserved_generation=r_a.claim_generation,
        pending_worker_id="wA",
    )

    # Lease expires before Stage C executes.
    clock.advance(6.0)
    with pytest.raises(StaleResetClaimDomainError):
        repo.activate_reset_takeover(
            "u1",
            op.operation_id,
            worker_id="wA",
            claim_generation=r_a.claim_generation,
            lease_seconds=60.0,
        )

    # Expired pending reservation stayed TAKEOVER_PENDING with its ORIGINAL expired lease!
    still_pending = repo.get_reset_operation("u1", op.operation_id)
    assert still_pending is not None
    assert still_pending.ownership_state == ResetOwnershipState.TAKEOVER_PENDING
    assert still_pending.worker_id is None
    assert still_pending.activation_token is None
    assert still_pending.lease_expires_at == original_pending_lease

    # Clock rollback does NOT let wA reactivate? Actually rollback wouldn't help once wB supersedes,
    # and BEFORE wB arrives, wB can cleanly supersede the expired TAKEOVER_PENDING at gen=2.
    r_b, ok_b = repo.reserve_reset_takeover(
        "u1", op.operation_id, worker_id="wB", lease_seconds=15.0
    )
    assert ok_b is True
    assert r_b.claim_generation == 2
    assert r_b.pending_worker_id == "wB"

    # Even if clock rolls back before wA's original expiry, wA (gen=1) stays dead.
    clock.rollback(300.0)
    with pytest.raises(StaleResetClaimDomainError):
        repo.activate_reset_takeover(
            "u1",
            op.operation_id,
            worker_id="wA",
            claim_generation=1,
            lease_seconds=60.0,
        )


def test_stage_d_rejects_expired_or_superseded_stage_c_and_races_cleanly(
    tmp_path: Path,
) -> None:
    """Stage D requires valid unexpired Stage C auth and rolls back if superseded concurrently."""
    clin_db = tmp_path / "stage_d_race.db"
    chat_db = tmp_path / "stage_d_race_chat.db"
    clock = _FakeClock()

    repo = ReportRepository(clin_db, clock=clock)
    _seed_user_with_two_reports(repo, "u1", "u1@example.com")
    ss = FencedSqliteSessionService(
        str(chat_db),
        clinical_verifier=repo.verify_completion_authorization,
        activation_verifier=repo.verify_activation_authorization,
    )
    fence = ss.fence_store
    assert fence is not None
    fence._clock = clock
    op, _ = ResetJournalService(repo).create_or_get_operation("u1", "stage-d-race")

    # Worker A completes Stage A -> B -> C with 5s lease.
    r_a, _ = repo.reserve_reset_takeover("u1", op.operation_id, worker_id="wA", lease_seconds=5.0)
    _cg1, rfg1 = fence.revoke_chat_reset_ownership(
        "u1", operation_id=op.operation_id, reserved_generation=1, pending_worker_id="wA"
    )
    act_a = repo.activate_reset_takeover(
        "u1", op.operation_id, worker_id="wA", claim_generation=1, lease_seconds=5.0
    )
    auth_a = repo.make_activation_authorization(act_a)

    # 1) Missing or forged activation auth is rejected; chat gate remains REVOKED & closed.
    with pytest.raises(StaleResetClaimDomainError):
        fence.activate_chat_reset_ownership(
            "u1",
            operation_id=op.operation_id,
            claim_generation=1,
            worker_id="wA",
            expected_reset_fence_generation=rfg1,
            activation_auth=None,
        )
    with pytest.raises(StaleResetClaimDomainError):
        fence.activate_chat_reset_ownership(
            "u1",
            operation_id=op.operation_id,
            claim_generation=1,
            worker_id="wA",
            expected_reset_fence_generation=rfg1,
            activation_auth=ResetActivationAuthorization(
                operation_id=op.operation_id,
                user_id="u1",
                worker_id="wA",
                claim_generation=1,
                activation_token="forged",
            ),
        )
    assert _read_chat_gate(chat_db, "u1")["active_reset_state"] == "REVOKED"
    assert _read_chat_gate(chat_db, "u1")["admission_closed"] == 1

    # 2) Clinical lease expires BEFORE Stage D -> Stage D rejects expired clinical activation!
    clock.advance(6.0)
    with pytest.raises(StaleResetClaimDomainError):
        fence.activate_chat_reset_ownership(
            "u1",
            operation_id=op.operation_id,
            claim_generation=1,
            worker_id="wA",
            expected_reset_fence_generation=rfg1,
            lease_expires_at="2099-01-01T00:00:00.000+00:00",
            activation_auth=auth_a,
        )
    assert _read_chat_gate(chat_db, "u1")["active_reset_state"] == "REVOKED"
    assert _read_chat_gate(chat_db, "u1")["admission_closed"] == 1

    # 3) Concurrent newer takeover C races DURING wB's Stage D (between clinical check and chat commit)!
    r_b, _ = repo.reserve_reset_takeover("u1", op.operation_id, worker_id="wB", lease_seconds=10.0)
    _cg2, rfg2 = fence.revoke_chat_reset_ownership(
        "u1", operation_id=op.operation_id, reserved_generation=2, pending_worker_id="wB"
    )
    act_b = repo.activate_reset_takeover(
        "u1", op.operation_id, worker_id="wB", claim_generation=2, lease_seconds=10.0
    )
    auth_b = repo.make_activation_authorization(act_b)

    # First check returns True (simulating wB valid just before chat commit), while wC supersedes in clin DB!
    check_calls = {"n": 0}

    def _racing_verifier(auth: ResetActivationAuthorization) -> bool:
        check_calls["n"] += 1
        if check_calls["n"] == 1:
            return repo.verify_activation_authorization(auth)
        if check_calls["n"] == 2:
            # Right before chat UPDATE commits, wB's lease expires and wC reserves Stage A (gen=3)!
            clock.advance(15.0)
            r_c, ok_c = repo.reserve_reset_takeover(
                "u1", op.operation_id, worker_id="wC", lease_seconds=30.0
            )
            assert ok_c is True and r_c.claim_generation == 3
        return repo.verify_activation_authorization(auth)

    with pytest.raises(StaleResetClaimDomainError):
        fence.activate_chat_reset_ownership(
            "u1",
            operation_id=op.operation_id,
            claim_generation=2,
            worker_id="wB",
            expected_reset_fence_generation=rfg2,
            lease_expires_at="2099-01-01T00:00:00.000+00:00",
            activation_auth=auth_b,
            activation_verifier=_racing_verifier,
        )

    # Rollback left chat gate safely REVOKED & closed; clock rollback never revives wA or wB!
    gate_mid = _read_chat_gate(chat_db, "u1")
    assert gate_mid["admission_closed"] == 1
    assert gate_mid["active_reset_state"] == "REVOKED"
    assert gate_mid["active_reset_worker_id"] is None

    clock.rollback(500.0)
    with pytest.raises(StaleResetClaimDomainError):
        fence.activate_chat_reset_ownership(
            "u1",
            operation_id=op.operation_id,
            claim_generation=2,
            worker_id="wB",
            expected_reset_fence_generation=rfg2,
            activation_auth=auth_b,
        )

    # Worker C (gen=3) completes Stage B -> C -> D and finishes recovery cleanly!
    _cg3, rfg3 = fence.revoke_chat_reset_ownership(
        "u1", operation_id=op.operation_id, reserved_generation=3, pending_worker_id="wC"
    )
    act_c = repo.activate_reset_takeover(
        "u1", op.operation_id, worker_id="wC", claim_generation=3, lease_seconds=30.0
    )
    # wB arriving late after C's Stage B/C is ALSO blocked cleanly!
    with pytest.raises(StaleResetClaimDomainError):
        fence.activate_chat_reset_ownership(
            "u1",
            operation_id=op.operation_id,
            claim_generation=2,
            worker_id="wB",
            expected_reset_fence_generation=rfg2,
            activation_auth=auth_b,
        )
    auth_c = repo.make_activation_authorization(act_c)
    chat_c = fence.activate_chat_reset_ownership(
        "u1",
        operation_id=op.operation_id,
        claim_generation=3,
        worker_id="wC",
        expected_reset_fence_generation=rfg3,
        activation_auth=auth_c,
    )
    assert chat_c.worker_id == "wC" and chat_c.claim_generation == 3

    repo.release_reset_operation_claim(ResetOrchestrator._make_claim(act_c))
    orch_c = ResetOrchestrator(
        repository=repo, session_service=ss, chat_db_path=chat_db, worker_id="wC", clock=clock
    )
    res = asyncio.run(orch_c.retry_operation(user_id="u1", operation_id=op.operation_id))
    assert res.reset_completed is True
    assert repo.list_reports("u1") == []
    assert _read_chat_gate(chat_db, "u1")["admission_closed"] == 0
    asyncio.run(ss.close())


@pytest.mark.parametrize("expire_boundary", ["stage_a", "stage_b", "stage_c"])
def test_recovery_after_expiration_at_each_handoff_boundary(
    tmp_path: Path, expire_boundary: str
) -> None:
    """Startup recovery cleanly supersedes expired leases left at Stage A, B, or C."""
    clin_db = tmp_path / f"exp_{expire_boundary}_clin.db"
    chat_db = tmp_path / f"exp_{expire_boundary}_chat.db"
    clock = _FakeClock()

    repo1 = ReportRepository(clin_db, clock=clock)
    _seed_user_with_two_reports(repo1, "u1", "u1@example.com")
    ss1 = FencedSqliteSessionService(
        str(chat_db),
        clinical_verifier=repo1.verify_completion_authorization,
        activation_verifier=repo1.verify_activation_authorization,
    )
    fence1 = ss1.fence_store
    assert fence1 is not None
    op, _ = ResetJournalService(repo1).create_or_get_operation("u1", f"b-{expire_boundary}")

    r1, _ = repo1.reserve_reset_takeover("u1", op.operation_id, worker_id="w1", lease_seconds=5.0)
    if expire_boundary in {"stage_b", "stage_c"}:
        fence1.revoke_chat_reset_ownership(
            "u1", operation_id=op.operation_id, reserved_generation=1, pending_worker_id="w1"
        )
    if expire_boundary == "stage_c":
        repo1.activate_reset_takeover(
            "u1", op.operation_id, worker_id="w1", claim_generation=1, lease_seconds=5.0
        )

    clock.advance(10.0)
    asyncio.run(ss1.close())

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
        worker_id="w2",
        lease_seconds=30.0,
        clock=clock,
    )
    recovered = asyncio.run(orch2.recover_incomplete_operations(drain_timeout_seconds=0.1))
    assert op.operation_id in recovered
    assert repo2.list_reports("u1") == []
    assert not repo2.is_mutation_gate_closed("u1")
    assert not fence1.is_gate_closed("u1")
    asyncio.run(ss2.close())


# ---------------------------------------------------------------------------
# 2. Analytics: Read-Only Dashboard GET & Mutation Permit Enforcement
# ---------------------------------------------------------------------------


def test_dashboard_get_is_readonly_when_derived_memory_absent(tmp_path: Path) -> None:
    """Dashboard and test analytics compute watch_state & transitions in memory without DB writes."""
    db_path = tmp_path / "analytics_ro.db"
    repo = ReportRepository(db_path)
    _seed_user_with_two_reports(repo, "u1", "u1@example.com", rebuild_memory=False)

    assert repo.get_all_user_test_profiles("u1") == {}
    assert repo.get_change_log("u1") == []

    svc = AnalyticsService(repo)
    dash = svc.get_dashboard("u1")
    assert dash.total_reports == 2
    assert dash.tracked_tests_count == 1
    assert len(dash.available_trends) == 1
    assert dash.available_trends[0].watch_state == "persistent_abnormal"
    assert dash.available_trends[0].latest_value == pytest.approx(11.8)

    detail = svc.get_test_analytics("u1", "CBC_HEMOGLOBIN")
    assert detail.derived_profile is not None
    assert detail.derived_profile.watch_state == "persistent_abnormal"
    assert detail.derived_profile.streak_length == 2
    assert len(detail.transitions) == 1

    # Zero persistence happened during GET analytics computations!
    assert repo.get_all_user_test_profiles("u1") == {}
    assert repo.get_change_log("u1") == []


def test_dashboard_race_with_reset_cannot_persist_stale_derived_data(
    tmp_path: Path,
) -> None:
    """Reproduces dashboard reading histories, pausing across reset completion, then resuming."""
    app = create_app(
        AppSettings(
            _env_file=None,
            database_path=str(tmp_path / "dash_race.db"),
            environment="test",
            reset_drain_timeout_seconds=1.0,
        )
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        reg = client.post(
            "/api/v1/auth/register",
            json={"email": "dash@example.com", "password": "Password123!", "full_name": "Dash"},
        ).json()["data"]
        user_id = reg["user"]["id"]
        headers = {"Authorization": f"Bearer {reg['access_token']}"}
        repo: ReportRepository = app.state.repository
        _seed_user_with_two_reports(repo, user_id, "dash@example.com", rebuild_memory=False)

        orig_get_profiles = repo.get_all_user_test_profiles
        histories_read = threading.Event()
        allow_dash_resume = threading.Event()
        dash_results: list[tuple[int, dict[str, Any]]] = []

        def _paused_get_profiles(uid: str) -> dict[str, DerivedTestProfile]:
            res = orig_get_profiles(uid)
            histories_read.set()
            assert allow_dash_resume.wait(timeout=5.0)
            return res

        repo.get_all_user_test_profiles = _paused_get_profiles  # type: ignore[method-assign]

        def _run_dash() -> None:
            r = client.get("/api/v1/analytics/dashboard", headers=headers)
            dash_results.append((r.status_code, r.json()))

        t = threading.Thread(target=_run_dash)
        t.start()
        assert histories_read.wait(timeout=5.0)

        # While dashboard request is mid-flight, reset runs to full completion!
        reset_resp = client.request(
            "DELETE",
            "/api/v1/user/data",
            headers={**headers, "Idempotency-Key": "dash-race-reset"},
            json={"confirm": True, "confirmation_phrase": "DELETE MY DATA"},
        )
        assert reset_resp.status_code == 200
        assert reset_resp.json()["data"]["reset_completed"] is True

        allow_dash_resume.set()
        t.join(timeout=5.0)
        repo.get_all_user_test_profiles = orig_get_profiles  # type: ignore[method-assign]

        assert len(dash_results) == 1 and dash_results[0][0] == 200
        # Zero stale derived profiles or transitions exist after reset completion!
        assert repo.get_all_user_test_profiles(user_id) == {}
        assert repo.get_change_log(user_id) == []
        assert repo.list_reports(user_id) == []

        # Subsequent dashboard confirms empty workspace cleanly.
        after = client.get("/api/v1/analytics/dashboard", headers=headers)
        assert after.status_code == 200
        assert after.json()["data"]["total_reports"] == 0


def test_no_repository_write_can_bypass_mutation_permits(tmp_path: Path) -> None:
    """Repository write methods fail closed without a live permit when strict or reset-engaged."""
    # 1) Strict repository rejects all write methods with mutation_permit=None outright.
    strict_repo = ReportRepository(tmp_path / "strict_permits.db", require_mutation_permit=True)
    strict_repo.create_user("u1", "u1@example.com", "U1", "hash")

    ing = IngestedReport(
        file_name="s.pdf",
        file_hash="strict-h",
        page_texts=["Lab"],
        raw_rows=[],
        metadata=ReportMetadata(report_date=None, lab_name="Lab", page_count=1),
    )
    out = ParseOutcome(results=[], unparsed_rows=[])

    with pytest.raises(StaleMutationPermitDomainError):
        strict_repo.save_report("u1", ing, out, datetime.date(2026, 7, 1), DateSource.USER_CONFIRMED)
    with pytest.raises(StaleMutationPermitDomainError):
        strict_repo.replace_derived_memory("u1", [], [])
    with pytest.raises(StaleMutationPermitDomainError):
        strict_repo.save_explanation_notes(
            "u1",
            [
                ExplanationNoteCreate(
                    report_id=1,
                    user_id="u1",
                    test_id="CBC_HEMOGLOBIN",
                    narrative="Note",
                    source="fallback",
                    retried=False,
                    validation_status="passed",
                    warnings=[],
                    report_ids=[1],
                    context_fingerprint="fp",
                )
            ],
        )
    with pytest.raises(StaleMutationPermitDomainError):
        strict_repo.save_report_explanation(
            "u1",
            ReportExplanationCreate(
                user_id="u1",
                report_id=1,
                report_label="2026-07-01",
                summary_text="Summary",
                source="fallback",
                retried=False,
                validation_status="passed",
                warnings=[],
                findings=[],
                report_ids=[1],
                context_fingerprint="fp",
                model_name=None,
            ),
        )
    with pytest.raises(StaleMutationPermitDomainError):
        strict_repo.resolve_result_parameter("u1", 1, 1, "CBC_HEMOGLOBIN")

    # Seed with a real permit, then verify post-reset unpermitted write also fails even on default repo.
    repo = ReportRepository(tmp_path / "post_reset_permits.db")
    r1, _ = _seed_user_with_two_reports(repo, "u1", "u1@example.com")
    op, _ = ResetJournalService(repo).create_or_get_operation("u1", "block-writes")
    repo.close_mutation_gate("u1", op.operation_id)

    for fn in (
        lambda: repo.replace_derived_memory("u1", [], []),
        lambda: repo.set_report_excluded(r1, True),
        lambda: repo.delete_report(r1),
        lambda: repo.save_report(
            "u1", ing, out, datetime.date(2026, 7, 2), DateSource.USER_CONFIRMED
        ),
    ):
        with pytest.raises(MutationBlockedByResetDomainError):
            fn()


# ---------------------------------------------------------------------------
# 3. Completion & Chat-Gate Reconciliation Reliability
# ---------------------------------------------------------------------------


def test_chat_gate_reopen_failure_blocks_completion_and_retries_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Chat gate reopening failure leaves FINALIZATION phase recoverable and never returns reset_completed=True."""
    app = create_app(
        AppSettings(
            _env_file=None,
            database_path=str(tmp_path / "reopen_fail.db"),
            environment="test",
            reset_drain_timeout_seconds=1.0,
        )
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        reg = client.post(
            "/api/v1/auth/register",
            json={"email": "fin@example.com", "password": "Password123!", "full_name": "Fin"},
        ).json()["data"]
        user_id = reg["user"]["id"]
        headers = {"Authorization": f"Bearer {reg['access_token']}"}
        repo: ReportRepository = app.state.repository
        _seed_user_with_two_reports(repo, user_id, "fin@example.com")
        assert client.post("/api/v1/chat/sessions", headers=headers).status_code == 201

        fence = app.state.chat_session_service.fence_store
        assert fence is not None
        orig_reopen = fence.reopen_gate_after_reset

        def _boom_reopen(*_a: Any, **_kw: Any) -> None:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(fence, "reopen_gate_after_reset", _boom_reopen)

        resp1 = client.request(
            "DELETE",
            "/api/v1/user/data",
            headers={**headers, "Idempotency-Key": "fin-fail-1"},
            json={"confirm": True, "confirmation_phrase": "DELETE MY DATA"},
        )
        assert resp1.status_code == 503
        err1 = resp1.json()["error"]
        op_id = err1["operation_id"]
        assert op_id is not None
        assert err1["code"] == "STORAGE_BUSY"
        assert err1["retryable"] is True

        # Journal must show RECOVERY_REQUIRED at FINALIZATION (NOT COMPLETED), and BOTH gates stay closed!
        st = client.get(f"/api/v1/user/data/reset-operations/{op_id}", headers=headers).json()["data"]
        assert st["status"] == "RECOVERY_REQUIRED"
        assert st["phase"] == "FINALIZATION"
        assert st["last_failure_code"] == "STORAGE_BUSY"
        assert st["completed_at"] is None
        assert repo.list_reports(user_id) == []
        assert repo.is_mutation_gate_closed(user_id) is True
        assert fence.is_gate_closed(user_id) is True

        # Idempotent replay while chat gate is closed must NOT return reset_completed=True!
        resp2 = client.request(
            "DELETE",
            "/api/v1/user/data",
            headers={**headers, "Idempotency-Key": "fin-fail-1"},
            json={"confirm": True, "confirmation_phrase": "DELETE MY DATA"},
        )
        assert resp2.status_code == 503
        assert resp2.json()["error"]["operation_id"] == op_id

        # Restore chat gate reopening -> retry completes cleanly and opens both gates!
        monkeypatch.setattr(fence, "reopen_gate_after_reset", orig_reopen)
        done = client.post(f"/api/v1/user/data/reset-operations/{op_id}/retry", headers=headers)
        assert done.status_code == 200
        d_data = done.json()["data"]
        assert d_data["operation_id"] == op_id
        assert d_data["status"] == "COMPLETED"
        assert d_data["phase"] == "COMPLETED"
        assert d_data["reset_completed"] is True
        assert repo.is_mutation_gate_closed(user_id) is False
        assert fence.is_gate_closed(user_id) is False
        assert client.post("/api/v1/chat/sessions", headers=headers).status_code == 201


def test_completed_operation_retry_reconciles_closed_chat_gate_or_fails_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Completed-operation replay/retry must reconcile closed chat gate before returning reset_completed=True."""
    clin_db = tmp_path / "comp_rec.db"
    chat_db = tmp_path / "comp_rec_chat.db"
    app = create_app(
        AppSettings(
            _env_file=None,
            database_path=str(clin_db),
            environment="test",
            enable_startup_reset_recovery=False,
        )
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        reg = client.post(
            "/api/v1/auth/register",
            json={"email": "crec@example.com", "password": "Password123!", "full_name": "CRec"},
        ).json()["data"]
        user_id = reg["user"]["id"]
        headers = {"Authorization": f"Bearer {reg['access_token']}"}
        repo: ReportRepository = app.state.repository
        fence = app.state.chat_session_service.fence_store
        assert fence is not None

        op, _ = ResetJournalService(repo).create_or_get_operation(user_id, "legacy-closed-chat")
        r1, _ = repo.reserve_reset_takeover(user_id, op.operation_id, worker_id="w1", lease_seconds=30.0)
        _cg, rfg = fence.revoke_chat_reset_ownership(
            user_id, operation_id=op.operation_id, reserved_generation=1, pending_worker_id="w1"
        )
        act = repo.activate_reset_takeover(
            user_id, op.operation_id, worker_id="w1", claim_generation=1, lease_seconds=30.0
        )
        c1 = ResetOrchestrator._make_claim(act)
        fence.activate_chat_reset_ownership(
            user_id,
            operation_id=op.operation_id,
            claim_generation=1,
            worker_id="w1",
            expected_reset_fence_generation=rfg,
            lease_expires_at=c1.lease_expires_at,
            activation_auth=repo.make_activation_authorization(act),
        )
        ResetJournalService(repo).transition_operation(
            user_id, op.operation_id, ResetOperationStatus.CHAT_DELETE_PENDING, claim=c1
        )
        ResetJournalService(repo).transition_operation(
            user_id, op.operation_id, ResetOperationStatus.CLINICAL_DELETE_PENDING, claim=c1
        )
        # Simulate external COMPLETED clinical commit while chat gate stayed closed.
        repo.delete_all_user_data(user_id, operation_id=op.operation_id, claim=c1, finalize=True)
        assert fence.is_gate_closed(user_id) is True

        # If reconciliation fails, retry does NOT return reset_completed=True!
        orig_rec = fence.reconcile_completed_gate

        def _fail_rec(*_a: Any, **_kw: Any) -> bool:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(fence, "reconcile_completed_gate", _fail_rec)
        fail_retry = client.post(
            f"/api/v1/user/data/reset-operations/{op.operation_id}/retry", headers=headers
        )
        assert fail_retry.status_code == 503
        assert fail_retry.json()["error"]["operation_id"] == op.operation_id
        assert fence.is_gate_closed(user_id) is True

        # Restore reconciliation -> idempotent replay/retry reconciles chat gate and succeeds!
        monkeypatch.setattr(fence, "reconcile_completed_gate", orig_rec)
        ok_retry = client.post(
            f"/api/v1/user/data/reset-operations/{op.operation_id}/retry", headers=headers
        )
        assert ok_retry.status_code == 200
        assert ok_retry.json()["data"]["reset_completed"] is True
        assert fence.is_gate_closed(user_id) is False


def test_startup_recovery_finishes_finalization_pending_and_reopens_both_gates(
    tmp_path: Path,
) -> None:
    """Crash after clinical deletion (FINALIZATION_PENDING) recovers on startup and opens both gates."""
    db_path = tmp_path / "startup_fin.db"
    chat_db = db_path.with_name("labbuddy_chat_sessions.db")
    clock = _FakeClock()

    repo1 = ReportRepository(db_path, clock=clock)
    _seed_user_with_two_reports(repo1, "u1", "u1@example.com")
    ss1 = FencedSqliteSessionService(
        str(chat_db),
        clinical_verifier=repo1.verify_completion_authorization,
        activation_verifier=repo1.verify_activation_authorization,
    )
    fence1 = ss1.fence_store
    assert fence1 is not None
    op, _ = ResetJournalService(repo1).create_or_get_operation("u1", "crash-finalization")

    r1, _ = repo1.reserve_reset_takeover("u1", op.operation_id, worker_id="w1", lease_seconds=5.0)
    _cg, rfg = fence1.revoke_chat_reset_ownership(
        "u1", operation_id=op.operation_id, reserved_generation=1, pending_worker_id="w1"
    )
    act = repo1.activate_reset_takeover(
        "u1", op.operation_id, worker_id="w1", claim_generation=1, lease_seconds=5.0
    )
    c1 = ResetOrchestrator._make_claim(act)
    repo1.close_mutation_gate("u1", op.operation_id, claim=c1)
    fence1.activate_chat_reset_ownership(
        "u1",
        operation_id=op.operation_id,
        claim_generation=1,
        worker_id="w1",
        expected_reset_fence_generation=rfg,
        lease_expires_at=c1.lease_expires_at,
        activation_auth=repo1.make_activation_authorization(act),
    )
    ResetJournalService(repo1).transition_operation(
        "u1", op.operation_id, ResetOperationStatus.CHAT_DELETE_PENDING, claim=c1
    )
    ResetJournalService(repo1).transition_operation(
        "u1", op.operation_id, ResetOperationStatus.CLINICAL_DELETE_PENDING, claim=c1
    )
    repo1.delete_all_user_data("u1", operation_id=op.operation_id, claim=c1, finalize=False)
    asyncio.run(ss1.close())

    mid_op = ResetJournalService(repo1).get_operation("u1", op.operation_id)
    assert mid_op.status == ResetOperationStatus.FINALIZATION_PENDING
    assert mid_op.phase == ResetOperationPhase.FINALIZATION
    assert repo1.is_mutation_gate_closed("u1") is True
    assert fence1.is_gate_closed("u1") is True

    # Simulate process restart via fresh FastAPI app lifespan startup recovery!
    restarted = create_app(
        AppSettings(
            _env_file=None,
            database_path=str(db_path),
            environment="test",
            enable_startup_reset_recovery=True,
        )
    )
    with TestClient(restarted, raise_server_exceptions=False):
        done = ResetJournalService(restarted.state.repository).get_operation("u1", op.operation_id)
        assert done.status == ResetOperationStatus.COMPLETED
        assert done.phase == ResetOperationPhase.COMPLETED
        assert restarted.state.repository.is_mutation_gate_closed("u1") is False
        assert restarted.state.chat_session_service.fence_store.is_gate_closed("u1") is False


def test_v7_to_v8_migration_preserves_reset_operations_and_foreign_keys(tmp_path: Path) -> None:
    """Upgrading v7 -> v8 rebuilds user_reset_operations cleanly with activation_token and FINALIZATION states."""
    db_path = tmp_path / "upgrade_v7_v8.db"
    with open_connection(db_path) as conn:
        with conn:
            for stmt in V7_DDL_STATEMENTS:
                conn.execute(stmt)
            conn.execute(
                "INSERT INTO users (id, email, full_name, password_hash, created_at) "
                "VALUES ('u1', 'u1@example.com', 'U1', 'h', '2026-08-01T00:00:00+00:00');"
            )
            conn.execute(
                "INSERT INTO user_reset_operations ("
                "  operation_id, user_id, idempotency_key, status, phase, attempt_count,"
                "  worker_id, claim_generation, ownership_state, lease_expires_at, created_at, updated_at"
                ") VALUES ("
                "  'op-v7', 'u1', 'k-v7', 'CLINICAL_DELETE_PENDING', 'CLINICAL_DELETE', 1,"
                "  'w1', 2, 'ACTIVE', '2026-08-01T12:05:00+00:00', '2026-08-01T12:00:00+00:00', '2026-08-01T12:00:00+00:00'"
                ");"
            )
            conn.execute(
                "INSERT INTO user_mutation_gates ("
                "  user_id, admission_closed, active_operation_id, gate_epoch, closed_at, updated_at"
                ") VALUES ('u1', 1, 'op-v7', 1, '2026-08-01T12:00:00+00:00', '2026-08-01T12:00:00+00:00');"
            )
            conn.execute("PRAGMA user_version = 7;")

    rep = ensure_schema_and_migrate(db_path)
    assert (rep.from_version, rep.to_version) == (7, SCHEMA_VERSION == 8 and 8)

    with open_connection(db_path) as conn:
        assert int(conn.execute("PRAGMA user_version;").fetchone()[0]) == 8
        assert conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []
        cols = {
            r["name"]
            for r in conn.execute("PRAGMA table_info(user_reset_operations);").fetchall()
        }
        assert "activation_token" in cols
        row = conn.execute(
            "SELECT status, phase, ownership_state, activation_token "
            "FROM user_reset_operations WHERE operation_id = 'op-v7';"
        ).fetchone()
        assert row is not None
        assert row["status"] == "CLINICAL_DELETE_PENDING"
        assert row["ownership_state"] == "ACTIVE"
        assert row["activation_token"] is None

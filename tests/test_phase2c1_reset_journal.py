"""Phase 2C.1 regression tests for durable reset-operation journal and state machine."""

import datetime
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import database.migrations as migrations_mod
from app.config import AppSettings
from app.exceptions import ConflictError, ResourceNotFoundError, ValidationAppError
from app.main import create_app
from database.connection import open_connection
from database.migrations import ensure_schema_and_migrate
from database.models import DateSource, ResetOperationPhase, ResetOperationStatus
from database.repository import ReportRepository
from database.schema import V3_DDL_STATEMENTS
from services.application.reset_journal_service import ResetJournalService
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


def _seed_user_and_report(repo: ReportRepository, user_id: str) -> None:
    if repo.get_user_by_id(user_id) is None:
        repo.create_user(user_id, f"{user_id}@example.com", user_id.title(), "hash")
    repo.save_report(
        user_id,
        IngestedReport(
            file_name=f"{user_id}.pdf",
            file_hash=f"hash_{user_id}",
            page_texts=["City Lab"],
            raw_rows=[],
            metadata=ReportMetadata(
                report_date=LabeledDate(
                    value=datetime.date(2026, 4, 1),
                    label="Report Date",
                    is_ambiguous=False,
                ),
                lab_name="City Lab",
                page_count=1,
            ),
        ),
        ParseOutcome(
            results=[
                ParsedResult(
                    original_name="Hemoglobin",
                    test_id="CBC_HEMOGLOBIN",
                    canonical_name="Hemoglobin",
                    value=14.2,
                    value_text="14.2",
                    unit="g/dL",
                    unit_normalized="g/dL",
                    value_canonical=14.2,
                    reference=ParsedRange(
                        low=13.0,
                        high=17.0,
                        range_type=RangeType.TWO_SIDED,
                        original_text="13.0 - 17.0",
                    ),
                    ref_low_canonical=13.0,
                    ref_high_canonical=17.0,
                    status=ResultStatus.NORMAL,
                    parse_status=ParseStatus.VERIFIED,
                    review_reasons=[],
                    source=SourceInfo(
                        page_number=1,
                        position=1,
                        method=ExtractionMethod.TABLE,
                        raw_text="Hb 14.2",
                    ),
                )
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 4, 1),
        DateSource.PARSED,
        rebuild_memory=True,
    )


def _create_v3_db_with_data(db_path: Path) -> None:
    """Create a realistic v3 database (without user_reset_operations) for migration testing."""
    conn = open_connection(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE;")
        for stmt in V3_DDL_STATEMENTS:
            conn.execute(stmt)
        migrations_mod.seed_parameter_registry_in_tx(conn)
        conn.execute(
            "INSERT INTO users (id, email, full_name, password_hash, is_active, created_at) "
            "VALUES ('u_v3', 'v3@example.com', 'V3 User', 'hash', 1, '2026-04-01T00:00:00+00:00');"
        )
        conn.execute(
            "INSERT INTO reports (user_id, file_hash, file_name, report_date, date_source, page_count, uploaded_at) "
            "VALUES ('u_v3', 'h1', 'r1.pdf', '2026-04-01', 'parsed', 1, '2026-04-01T00:00:00+00:00');"
        )
        conn.execute("PRAGMA user_version = 3;")
        conn.commit()
    finally:
        conn.close()


def test_fresh_schema_v4_and_v3_to_v4_migration_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fresh DB initializes at v4; v3 DB migrates additively; failed migration rolls back safely."""
    # 1) Fresh DB contains user_reset_operations and partial unique index.
    fresh_db = tmp_path / "fresh_v4.db"
    rep_fresh = ensure_schema_and_migrate(fresh_db)
    assert (rep_fresh.from_version, rep_fresh.to_version) == (0, 4)

    with open_connection(fresh_db) as conn:
        assert conn.execute("PRAGMA user_version;").fetchone()[0] == 4
        indexes = {
            r["name"]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'user_reset_operations';"
            ).fetchall()
        }
        assert "uq_user_reset_operations_one_active" in indexes
        assert "idx_user_reset_operations_user_created" in indexes
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []

    # 2) Existing v3 DB migration failure rolls back cleanly leaving user_version == 3.
    v3_db = tmp_path / "mig_v3.db"
    _create_v3_db_with_data(v3_db)

    orig_indexes = migrations_mod.CREATE_USER_RESET_OPERATIONS_INDEXES
    monkeypatch.setattr(
        migrations_mod,
        "CREATE_USER_RESET_OPERATIONS_INDEXES",
        ("INVALID SQL STATEMENT FOR ROLLBACK TEST;",),
    )
    with pytest.raises(sqlite3.OperationalError):
        ensure_schema_and_migrate(v3_db)

    with open_connection(v3_db) as conn:
        assert conn.execute("PRAGMA user_version;").fetchone()[0] == 3
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='user_reset_operations';"
        ).fetchone()
        assert has_tbl is None
        assert conn.execute("SELECT COUNT(*) FROM reports WHERE user_id='u_v3';").fetchone()[0] == 1

    # 3) Restoring DDL migrates v3 -> v4 preserving existing clinical rows; repeat is a no-op.
    monkeypatch.setattr(migrations_mod, "CREATE_USER_RESET_OPERATIONS_INDEXES", orig_indexes)
    rep_mig = ensure_schema_and_migrate(v3_db)
    assert (rep_mig.from_version, rep_mig.to_version) == (3, 4)
    rep_noop = ensure_schema_and_migrate(v3_db)
    assert (rep_noop.from_version, rep_noop.to_version) == (4, 4)

    with open_connection(v3_db) as conn:
        assert conn.execute("PRAGMA user_version;").fetchone()[0] == 4
        assert conn.execute("SELECT COUNT(*) FROM users WHERE id='u_v3';").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM reports WHERE user_id='u_v3';").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []


def test_journal_persistence_idempotency_isolation_and_survival(tmp_path: Path) -> None:
    """Journal records are user-scoped, idempotent, stable, and survive clinical deletion."""
    db_path = tmp_path / "journal.db"
    repo = ReportRepository(db_path)
    _seed_user_and_report(repo, "alice")
    _seed_user_and_report(repo, "bob")
    svc = ResetJournalService(repo)

    op1, created1 = svc.create_or_get_operation("alice", "key-1")
    assert created1 is True
    uuid.UUID(op1.operation_id)
    assert op1.status == ResetOperationStatus.REQUESTED
    assert op1.phase == ResetOperationPhase.REQUESTED
    assert op1.attempt_count == 0
    assert op1.completed_at is None

    # Same key returns existing operation with identical ID.
    op1_dup, created1_dup = svc.create_or_get_operation("alice", "key-1")
    assert created1_dup is False
    assert op1_dup.operation_id == op1.operation_id

    # Different key while active is rejected.
    with pytest.raises(ConflictError) as active_exc:
        svc.create_or_get_operation("alice", "key-2")
    assert active_exc.value.error_code == "RESET_OPERATION_ACTIVE"

    # Cross-user isolation: Bob can reuse "key-1" independently and cannot read Alice's op.
    op_bob, bob_created = svc.create_or_get_operation("bob", "key-1")
    assert bob_created is True
    assert op_bob.operation_id != op1.operation_id
    assert repo.get_reset_operation("bob", op1.operation_id) is None
    with pytest.raises(ResourceNotFoundError):
        svc.get_operation("bob", op1.operation_id)

    # Complete Alice's op, then confirm a new op with a new key is permitted.
    svc.transition_operation("alice", op1.operation_id, ResetOperationStatus.CHAT_DELETE_PENDING)
    svc.transition_operation("alice", op1.operation_id, ResetOperationStatus.CLINICAL_DELETE_PENDING)
    done = svc.transition_operation("alice", op1.operation_id, ResetOperationStatus.COMPLETED)
    assert done.status == ResetOperationStatus.COMPLETED
    assert done.completed_at is not None

    # Journal survives clinical deletion (and ON DELETE RESTRICT blocks accidental user drop).
    repo.delete_all_user_data("alice")
    retained = svc.get_operation("alice", op1.operation_id)
    assert retained.status == ResetOperationStatus.COMPLETED
    with open_connection(db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM users WHERE id = 'alice';")

    op2, created2 = svc.create_or_get_operation("alice", "key-2")
    assert created2 is True
    assert op2.operation_id != op1.operation_id
    assert svc.get_active_operation("alice").operation_id == op2.operation_id  # type: ignore[union-attr]


def test_state_machine_transitions_recovery_and_failure_code_sanitization(
    tmp_path: Path,
) -> None:
    """Only valid forward transitions succeed; RECOVERY_REQUIRED preserves phase; COMPLETED is terminal."""
    repo = ReportRepository(tmp_path / "sm.db")
    _seed_user_and_report(repo, "u1")
    svc = ResetJournalService(repo)

    op, _ = svc.create_or_get_operation("u1", "sm-key-1")

    # Invalid skip directly to COMPLETED from REQUESTED.
    with pytest.raises(ConflictError) as bad_skip:
        svc.transition_operation("u1", op.operation_id, ResetOperationStatus.COMPLETED)
    assert bad_skip.value.error_code == "INVALID_RESET_TRANSITION"
    assert svc.get_operation("u1", op.operation_id).status == ResetOperationStatus.REQUESTED

    # Duplicate transition to same state is idempotent.
    chat_op = svc.transition_operation("u1", op.operation_id, ResetOperationStatus.CHAT_DELETE_PENDING)
    chat_op_again = svc.transition_operation("u1", op.operation_id, ResetOperationStatus.CHAT_DELETE_PENDING)
    assert chat_op_again.status == chat_op.status
    assert chat_op_again.phase == ResetOperationPhase.CHAT_DELETE
    assert chat_op_again.updated_at == chat_op.updated_at

    # Advance to CLINICAL_DELETE_PENDING, then fail -> RECOVERY_REQUIRED retains CLINICAL_DELETE phase.
    svc.transition_operation("u1", op.operation_id, ResetOperationStatus.CLINICAL_DELETE_PENDING)
    with pytest.raises(ValidationAppError):
        svc.record_failure("u1", op.operation_id, "raw sqlite error /path/to/db secret")
    rec_op = svc.record_failure("u1", op.operation_id, "STORAGE_BUSY")
    assert rec_op.status == ResetOperationStatus.RECOVERY_REQUIRED
    assert rec_op.phase == ResetOperationPhase.CLINICAL_DELETE
    assert rec_op.attempt_count == 1
    assert rec_op.last_failure_code == "STORAGE_BUSY"

    # Cannot recover backward from CLINICAL_DELETE to CHAT_DELETE_PENDING.
    with pytest.raises(ConflictError) as bad_back:
        svc.transition_operation("u1", op.operation_id, ResetOperationStatus.CHAT_DELETE_PENDING)
    assert bad_back.value.error_code == "INVALID_RESET_TRANSITION"
    assert svc.get_operation("u1", op.operation_id).phase == ResetOperationPhase.CLINICAL_DELETE

    # Forward recovery to CLINICAL_DELETE_PENDING then COMPLETED succeeds.
    svc.transition_operation("u1", op.operation_id, ResetOperationStatus.CLINICAL_DELETE_PENDING)
    done = svc.transition_operation("u1", op.operation_id, ResetOperationStatus.COMPLETED)
    assert done.status == ResetOperationStatus.COMPLETED
    assert done.phase == ResetOperationPhase.COMPLETED
    assert done.last_failure_code is None
    assert done.completed_at is not None

    # Repeated COMPLETED is idempotent, while any active transition or failure is rejected.
    done_again = svc.transition_operation("u1", op.operation_id, ResetOperationStatus.COMPLETED)
    assert done_again.completed_at == done.completed_at
    for target in (
        ResetOperationStatus.REQUESTED,
        ResetOperationStatus.CHAT_DELETE_PENDING,
        ResetOperationStatus.CLINICAL_DELETE_PENDING,
        ResetOperationStatus.RECOVERY_REQUIRED,
    ):
        with pytest.raises(ConflictError) as term_exc:
            svc.transition_operation("u1", op.operation_id, target)
        assert term_exc.value.error_code == "INVALID_RESET_TRANSITION"
    with pytest.raises(ConflictError):
        svc.record_failure("u1", op.operation_id, "STORAGE_BUSY")


def test_concurrent_reset_intent_and_failed_transition_atomicity(
    tmp_path: Path,
) -> None:
    """Simultaneous reset-intent calls produce exactly one active row; failed transition leaves prior state."""
    db_path = tmp_path / "conc.db"
    repo = ReportRepository(db_path)
    _seed_user_and_report(repo, "u_conc")
    svc = ResetJournalService(repo)

    barrier = threading.Barrier(6)
    created_ids: list[str] = []
    conflicts: list[str] = []
    unexpected: list[Exception] = []
    lock = threading.Lock()

    def _worker(idx: int) -> None:
        key = "same-key" if idx < 3 else f"other-key-{idx}"
        try:
            barrier.wait()
            op, _created = svc.create_or_get_operation("u_conc", key)
            with lock:
                created_ids.append(op.operation_id)
        except ConflictError as exc:
            with lock:
                conflicts.append(exc.error_code)
        except Exception as exc:
            with lock:
                unexpected.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert unexpected == []
    # Exactly one unique operation ID exists across all successful/idempotent calls.
    assert len(set(created_ids)) == 1
    with open_connection(db_path) as conn:
        active_count = conn.execute(
            "SELECT COUNT(*) FROM user_reset_operations "
            "WHERE user_id = 'u_conc' AND status != 'COMPLETED';"
        ).fetchone()[0]
        assert active_count == 1

    # Failed transition (database CHECK constraint or validator error) leaves prior state intact.
    op_id = created_ids[0]

    def _exploding_validator(_cur: Any, _tgt: Any) -> Any:
        raise RuntimeError("simulated mid-transition crash")

    with pytest.raises(RuntimeError, match="simulated mid-transition crash"):
        repo.transition_reset_operation(
            "u_conc",
            op_id,
            ResetOperationStatus.CHAT_DELETE_PENDING,
            transition_validator=_exploding_validator,
        )
    after = svc.get_operation("u_conc", op_id)
    assert after.status == ResetOperationStatus.REQUESTED
    assert after.phase == ResetOperationPhase.REQUESTED
    assert after.attempt_count == 0


def test_reset_operation_status_endpoints_auth_and_isolation(tmp_path: Path) -> None:
    """Status endpoints require auth, scope by caller, return 404 cross-user, and do not delete data."""
    app = create_app(
        AppSettings(_env_file=None, database_path=str(tmp_path / "api_rj.db"), environment="test")
    )
    client = TestClient(app, raise_server_exceptions=False)

    assert client.get("/api/v1/user/data/reset-operations/active").status_code == 401
    assert client.get("/api/v1/user/data/reset-operations/fake-id").status_code == 401

    reg_a = client.post(
        "/api/v1/auth/register",
        json={"email": "a@example.com", "password": "Password123!", "full_name": "Alice"},
    ).json()["data"]
    reg_b = client.post(
        "/api/v1/auth/register",
        json={"email": "b@example.com", "password": "Password123!", "full_name": "Bob"},
    ).json()["data"]
    h_a = {"Authorization": f"Bearer {reg_a['access_token']}"}
    h_b = {"Authorization": f"Bearer {reg_b['access_token']}"}

    assert client.get("/api/v1/user/data/reset-operations/active", headers=h_a).json()["data"] is None

    svc = ResetJournalService(app.state.repository)
    op_a, _ = svc.create_or_get_operation(reg_a["user"]["id"], "api-key-a")

    active_a = client.get("/api/v1/user/data/reset-operations/active", headers=h_a)
    assert active_a.status_code == 200
    assert active_a.json()["data"]["operation_id"] == op_a.operation_id
    assert active_a.json()["data"]["status"] == "REQUESTED"
    assert "user_id" not in active_a.json()["data"]

    detail_a = client.get(f"/api/v1/user/data/reset-operations/{op_a.operation_id}", headers=h_a)
    assert detail_a.status_code == 200
    assert detail_a.json()["data"]["operation_id"] == op_a.operation_id

    # Cross-user access returns 404 and active returns None for Bob.
    assert client.get(f"/api/v1/user/data/reset-operations/{op_a.operation_id}", headers=h_b).status_code == 404
    assert client.get("/api/v1/user/data/reset-operations/active", headers=h_b).json()["data"] is None

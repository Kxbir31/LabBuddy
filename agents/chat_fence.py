"""Chat-database-native fencing gates, writer permits, and generation-fenced reset handoff."""

from __future__ import annotations

import datetime
import sqlite3
import threading
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from database.models import (
    ChatWritePermit,
    ResetActivationAuthorization,
    ResetChatFenceClaim,
    ResetCompletionAuthorization,
)
from services.errors import (
    MutationBlockedByResetDomainError,
    StaleMutationPermitDomainError,
    StaleResetClaimDomainError,
)

CREATE_CHAT_USER_GATES_TABLE = """
CREATE TABLE IF NOT EXISTS chat_user_gates (
    user_id TEXT PRIMARY KEY,
    admission_closed INTEGER NOT NULL DEFAULT 0 CHECK (admission_closed IN (0, 1)),
    generation INTEGER NOT NULL DEFAULT 1 CHECK (generation >= 1),
    reset_fence_generation INTEGER NOT NULL DEFAULT 0 CHECK (reset_fence_generation >= 0),
    active_reset_state TEXT NOT NULL DEFAULT 'NONE'
        CHECK (active_reset_state IN ('NONE', 'REVOKED', 'ACTIVE')),
    active_operation_id TEXT,
    active_reset_claim_generation INTEGER,
    active_reset_worker_id TEXT,
    pending_reset_worker_id TEXT,
    active_reset_lease_expires_at TEXT,
    closed_at TEXT,
    updated_at TEXT NOT NULL
);
"""

CREATE_CHAT_WRITE_PERMITS_TABLE = """
CREATE TABLE IF NOT EXISTS chat_write_permits (
    permit_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    operation_name TEXT NOT NULL,
    worker_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    state TEXT NOT NULL CHECK (state IN ('ACTIVE', 'RELEASED', 'EXPIRED')),
    acquired_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    released_at TEXT
);
"""

CREATE_CHAT_WRITE_PERMITS_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_chat_write_permits_user_state "
    "ON chat_write_permits(user_id, state, expires_at);"
)

CHAT_FENCE_DDL_STATEMENTS = (
    CREATE_CHAT_USER_GATES_TABLE,
    CREATE_CHAT_WRITE_PERMITS_TABLE,
    CREATE_CHAT_WRITE_PERMITS_INDEX,
)

_GATE_MIGRATION_COLUMNS = (
    (
        "reset_fence_generation",
        "ALTER TABLE chat_user_gates ADD COLUMN reset_fence_generation INTEGER NOT NULL DEFAULT 0;",
    ),
    (
        "active_reset_state",
        "ALTER TABLE chat_user_gates ADD COLUMN active_reset_state TEXT NOT NULL DEFAULT 'NONE';",
    ),
    (
        "pending_reset_worker_id",
        "ALTER TABLE chat_user_gates ADD COLUMN pending_reset_worker_id TEXT;",
    ),
    (
        "active_reset_lease_expires_at",
        "ALTER TABLE chat_user_gates ADD COLUMN active_reset_lease_expires_at TEXT;",
    ),
)

_DB_NOW_ISO_SQL = "strftime('%Y-%m-%dT%H:%M:%f+00:00', unixepoch('now', 'subsec'), 'unixepoch', 'subsec')"
_DB_OFFSET_ISO_SQL = "strftime('%Y-%m-%dT%H:%M:%f+00:00', unixepoch('now', 'subsec') + ?, 'unixepoch', 'subsec')"
_DB_EXPIRY_VALID_EXPR = "unixepoch({col}, 'subsec') > unixepoch('now', 'subsec')"


def _format_utc_iso_ms(dt: datetime.datetime) -> str:
    utc_dt = dt.astimezone(datetime.timezone.utc)
    return f"{utc_dt:%Y-%m-%dT%H:%M:%S}.{utc_dt.microsecond // 1000:03d}+00:00"


def ensure_chat_fence_schema_sync(connection: sqlite3.Connection) -> None:
    """Create chat fencing tables and columns idempotently on a sqlite3 connection."""
    for statement in CHAT_FENCE_DDL_STATEMENTS:
        connection.execute(statement)
    cols = {
        r[1]
        for r in connection.execute("PRAGMA table_info(chat_user_gates);").fetchall()
    }
    for col_name, alter_sql in _GATE_MIGRATION_COLUMNS:
        if col_name not in cols:
            connection.execute(alter_sql)


async def ensure_chat_fence_schema_async(db: Any) -> None:
    """Create chat fencing tables and columns idempotently on an aiosqlite connection."""
    for statement in CHAT_FENCE_DDL_STATEMENTS:
        await db.execute(statement)
    async with db.execute("PRAGMA table_info(chat_user_gates);") as cursor:
        cols = {row[1] for row in await cursor.fetchall()}
    for col_name, alter_sql in _GATE_MIGRATION_COLUMNS:
        if col_name not in cols:
            await db.execute(alter_sql)


async def assert_chat_writer_fence_in_tx(
    db: Any,
    *,
    user_id: str,
    permit: ChatWritePermit | None,
) -> None:
    """Verify inside an active BEGIN IMMEDIATE transaction that the chat writer permit is valid."""
    if permit is None:
        raise StaleMutationPermitDomainError(
            "Chat write permit is required for ADK session persistence."
        )
    if permit.user_id != user_id:
        raise StaleMutationPermitDomainError(
            "Chat write permit does not match authenticated user."
        )

    async with db.execute(
        "SELECT admission_closed, generation FROM chat_user_gates WHERE user_id = ?;",
        (user_id,),
    ) as cursor:
        gate_row = await cursor.fetchone()

    if gate_row is None:
        raise StaleMutationPermitDomainError(
            "Chat user gate missing for active writer permit."
        )
    if int(gate_row["admission_closed"]) == 1:
        raise MutationBlockedByResetDomainError(
            "Your workspace data reset is in progress. Conversation writes are temporarily blocked."
        )
    if int(gate_row["generation"]) != permit.generation:
        raise StaleMutationPermitDomainError(
            "Chat write permit generation is stale after a reset boundary."
        )

    async with db.execute(
        f"""
        SELECT state, generation,
               CASE WHEN {_DB_EXPIRY_VALID_EXPR.format(col='expires_at')} THEN 1 ELSE 0 END AS lease_valid
        FROM chat_write_permits
        WHERE permit_id = ? AND user_id = ?;
        """,
        (permit.permit_id, user_id),
    ) as cursor:
        permit_row = await cursor.fetchone()

    if (
        permit_row is None
        or permit_row["state"] != "ACTIVE"
        or int(permit_row["generation"]) != permit.generation
        or int(permit_row["lease_valid"]) != 1
    ):
        raise StaleMutationPermitDomainError(
            "Chat write permit expired or is no longer active."
        )


async def assert_chat_reset_fence_in_tx(
    db: Any,
    *,
    user_id: str,
    claim: ResetChatFenceClaim | None,
) -> None:
    """Verify inside BEGIN IMMEDIATE by generation and ownership state (never wall-clock)."""
    if claim is None:
        raise StaleResetClaimDomainError(
            "Reset fence claim is required for destructive chat operations."
        )
    if claim.user_id != user_id:
        raise StaleResetClaimDomainError(
            "Reset fence claim does not match target user."
        )

    async with db.execute(
        """
        SELECT admission_closed, generation, reset_fence_generation, active_reset_state,
               active_operation_id, active_reset_claim_generation, active_reset_worker_id
        FROM chat_user_gates
        WHERE user_id = ?;
        """,
        (user_id,),
    ) as cursor:
        gate_row = await cursor.fetchone()

    if gate_row is None:
        raise StaleResetClaimDomainError(
            "Chat reset gate is not initialized for target user."
        )
    if (
        int(gate_row["admission_closed"]) != 1
        or gate_row["active_reset_state"] != "ACTIVE"
        or gate_row["active_operation_id"] != claim.operation_id
        or gate_row["active_reset_claim_generation"] is None
        or int(gate_row["active_reset_claim_generation"]) != claim.claim_generation
        or gate_row["active_reset_worker_id"] != claim.worker_id
        or int(gate_row["generation"]) != claim.chat_generation
        or int(gate_row["reset_fence_generation"]) != claim.reset_fence_generation
    ):
        raise StaleResetClaimDomainError(
            "Reset worker chat fence claim was revoked, superseded, or not yet activated."
        )


class ChatFenceStore:
    """Thread-safe SQLite store managing chat DB gates, permits, and generation-fenced handoffs."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        clock: Callable[[], datetime.datetime] | None = None,
        clinical_verifier: Callable[[ResetCompletionAuthorization], bool] | None = None,
        activation_verifier: Callable[[ResetActivationAuthorization], bool] | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self._clock = clock or (lambda: datetime.datetime.now(datetime.timezone.utc))
        self._clinical_verifier = clinical_verifier
        self._activation_verifier = activation_verifier
        self._schema_lock = threading.Lock()
        self._schema_ready = False

    def set_clinical_verifier(
        self, verifier: Callable[[ResetCompletionAuthorization], bool] | None
    ) -> None:
        self._clinical_verifier = verifier

    def set_activation_verifier(
        self, verifier: Callable[[ResetActivationAuthorization], bool] | None
    ) -> None:
        self._activation_verifier = verifier

    def is_gate_closed(self, user_id: str) -> bool:
        """Return True if chat admission is currently closed for user_id."""
        if not self.db_path.is_file():
            return False
        self._ensure_schema()
        conn = self._open_conn()
        try:
            row = conn.execute(
                "SELECT admission_closed FROM chat_user_gates WHERE user_id = ?;",
                (user_id,),
            ).fetchone()
            return row is not None and int(row["admission_closed"]) == 1
        finally:
            conn.close()

    def _now_iso(self) -> str:
        return _format_utc_iso_ms(self._clock())

    def _open_conn(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _ensure_schema(self) -> None:
        if self._schema_ready:
            return
        with self._schema_lock:
            if self._schema_ready:
                return
            conn = self._open_conn()
            try:
                conn.execute("PRAGMA journal_mode = WAL;")
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    ensure_chat_fence_schema_sync(conn)
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                self._schema_ready = True
            finally:
                conn.close()

    def acquire_write_permit(
        self,
        user_id: str,
        operation_name: str,
        *,
        worker_id: str = "chat-worker",
        ttl_seconds: float = 60.0,
    ) -> ChatWritePermit:
        """Atomically verify chat admission is open and record an ACTIVE ChatWritePermit."""
        self._ensure_schema()
        conn = self._open_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                now_iso, expires_iso = conn.execute(
                    f"SELECT {_DB_NOW_ISO_SQL}, {_DB_OFFSET_ISO_SQL};",
                    (max(0.05, ttl_seconds),),
                ).fetchone()
                conn.execute(
                    """
                    INSERT OR IGNORE INTO chat_user_gates (
                        user_id, admission_closed, generation, reset_fence_generation,
                        active_reset_state, active_operation_id, active_reset_claim_generation,
                        active_reset_worker_id, pending_reset_worker_id,
                        active_reset_lease_expires_at, closed_at, updated_at
                    ) VALUES (?, 0, 1, 0, 'NONE', NULL, NULL, NULL, NULL, NULL, NULL, ?);
                    """,
                    (user_id, now_iso),
                )
                gate_row = conn.execute(
                    "SELECT admission_closed, generation FROM chat_user_gates WHERE user_id = ?;",
                    (user_id,),
                ).fetchone()
                if gate_row is None or int(gate_row["admission_closed"]) == 1:
                    raise MutationBlockedByResetDomainError(
                        "Your workspace data reset is in progress. Conversation writes are temporarily blocked."
                    )

                generation = int(gate_row["generation"])
                permit_id = str(uuid.uuid4())
                conn.execute(
                    """
                    INSERT INTO chat_write_permits (
                        permit_id, user_id, operation_name, worker_id, generation,
                        state, acquired_at, heartbeat_at, expires_at, released_at
                    ) VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?, NULL);
                    """,
                    (
                        permit_id,
                        user_id,
                        operation_name,
                        worker_id,
                        generation,
                        now_iso,
                        now_iso,
                        expires_iso,
                    ),
                )
                conn.commit()
                return ChatWritePermit(
                    permit_id=permit_id,
                    user_id=user_id,
                    operation_name=operation_name,
                    worker_id=worker_id,
                    generation=generation,
                )
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()

    def heartbeat_write_permit(
        self, permit: ChatWritePermit, *, ttl_seconds: float = 60.0
    ) -> None:
        """Extend a live ChatWritePermit without reviving expired/post-reset permits."""
        self._ensure_schema()
        conn = self._open_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                gate_row = conn.execute(
                    "SELECT admission_closed, generation FROM chat_user_gates WHERE user_id = ?;",
                    (permit.user_id,),
                ).fetchone()
                if gate_row is None:
                    raise StaleMutationPermitDomainError(
                        "Chat user gate missing for permit heartbeat."
                    )
                if (
                    int(gate_row["admission_closed"]) == 0
                    and int(gate_row["generation"]) != permit.generation
                ):
                    raise StaleMutationPermitDomainError(
                        "Chat write permit generation is stale after reset completion."
                    )

                now_iso, expires_iso = conn.execute(
                    f"SELECT {_DB_NOW_ISO_SQL}, {_DB_OFFSET_ISO_SQL};",
                    (max(0.05, ttl_seconds),),
                ).fetchone()
                cursor = conn.execute(
                    f"""
                    UPDATE chat_write_permits
                    SET heartbeat_at = ?, expires_at = ?
                    WHERE permit_id = ?
                      AND user_id = ?
                      AND generation = ?
                      AND state = 'ACTIVE'
                      AND {_DB_EXPIRY_VALID_EXPR.format(col='expires_at')};
                    """,
                    (
                        now_iso,
                        expires_iso,
                        permit.permit_id,
                        permit.user_id,
                        permit.generation,
                    ),
                )
                if cursor.rowcount != 1:
                    raise StaleMutationPermitDomainError(
                        "Chat write permit expired or is no longer active."
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()

    def release_write_permit(self, permit: ChatWritePermit) -> None:
        """Mark an ACTIVE ChatWritePermit as RELEASED cleanly."""
        self._ensure_schema()
        conn = self._open_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                now_iso = conn.execute(f"SELECT {_DB_NOW_ISO_SQL};").fetchone()[0]
                conn.execute(
                    """
                    UPDATE chat_write_permits
                    SET state = 'RELEASED', released_at = ?
                    WHERE permit_id = ? AND user_id = ? AND state = 'ACTIVE';
                    """,
                    (now_iso, permit.permit_id, permit.user_id),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()

    def count_active_write_permits(self, user_id: str) -> int:
        """Expire elapsed chat write permits safely and return remaining ACTIVE count."""
        self._ensure_schema()
        conn = self._open_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                now_iso = conn.execute(f"SELECT {_DB_NOW_ISO_SQL};").fetchone()[0]
                conn.execute(
                    f"""
                    UPDATE chat_write_permits
                    SET state = 'EXPIRED', released_at = ?
                    WHERE user_id = ?
                      AND state = 'ACTIVE'
                      AND NOT ({_DB_EXPIRY_VALID_EXPR.format(col='expires_at')});
                    """,
                    (now_iso, user_id),
                )
                cnt = int(
                    conn.execute(
                        f"""
                        SELECT COUNT(*) FROM chat_write_permits
                        WHERE user_id = ?
                          AND state = 'ACTIVE'
                          AND {_DB_EXPIRY_VALID_EXPR.format(col='expires_at')};
                        """,
                        (user_id,),
                    ).fetchone()[0]
                )
                conn.commit()
                return cnt
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()

    def revoke_chat_reset_ownership(
        self,
        user_id: str,
        *,
        operation_id: str,
        reserved_generation: int,
        pending_worker_id: str,
    ) -> tuple[int, int]:
        """Stage B: Irreversibly revoke any prior chat reset owner without activating the new one."""
        if reserved_generation < 1 or not pending_worker_id:
            raise StaleResetClaimDomainError(
                "Valid reserved generation and pending worker ID are required for chat revocation."
            )
        self._ensure_schema()
        conn = self._open_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                now_iso = self._now_iso()
                conn.execute(
                    """
                    INSERT OR IGNORE INTO chat_user_gates (
                        user_id, admission_closed, generation, reset_fence_generation,
                        active_reset_state, active_operation_id, active_reset_claim_generation,
                        active_reset_worker_id, pending_reset_worker_id,
                        active_reset_lease_expires_at, closed_at, updated_at
                    ) VALUES (?, 0, 1, 0, 'NONE', NULL, NULL, NULL, NULL, NULL, NULL, ?);
                    """,
                    (user_id, now_iso),
                )
                row = conn.execute(
                    "SELECT * FROM chat_user_gates WHERE user_id = ?;",
                    (user_id,),
                ).fetchone()
                assert row is not None

                existing_op = row["active_operation_id"]
                existing_claim_gen = row["active_reset_claim_generation"]
                existing_state = row["active_reset_state"]
                existing_pending = row["pending_reset_worker_id"]
                if (
                    int(row["admission_closed"]) == 1
                    and existing_op is not None
                    and existing_op != operation_id
                ):
                    raise StaleResetClaimDomainError(
                        "Chat reset gate is owned by another active reset operation."
                    )

                if existing_op == operation_id and existing_claim_gen is not None:
                    existing_gen_int = int(existing_claim_gen)
                    if reserved_generation < existing_gen_int:
                        raise StaleResetClaimDomainError(
                            "Pending takeover generation is older than chat fence claim generation."
                        )
                    if reserved_generation == existing_gen_int:
                        if existing_state == "ACTIVE":
                            raise StaleResetClaimDomainError(
                                "Generation is already past revocation stage."
                            )
                        if (
                            existing_state == "REVOKED"
                            and existing_pending != pending_worker_id
                        ):
                            raise StaleResetClaimDomainError(
                                "Chat revocation at this generation belongs to another worker."
                            )

                conn.execute(
                    """
                    UPDATE chat_user_gates
                    SET admission_closed = 1,
                        generation = CASE WHEN admission_closed = 0 THEN generation + 1 ELSE generation END,
                        reset_fence_generation = reset_fence_generation + 1,
                        active_reset_state = 'REVOKED',
                        active_operation_id = ?,
                        active_reset_claim_generation = ?,
                        active_reset_worker_id = NULL,
                        pending_reset_worker_id = ?,
                        active_reset_lease_expires_at = NULL,
                        closed_at = COALESCE(closed_at, ?),
                        updated_at = ?
                    WHERE user_id = ?;
                    """,
                    (
                        operation_id,
                        reserved_generation,
                        pending_worker_id,
                        now_iso,
                        now_iso,
                        user_id,
                    ),
                )
                updated = conn.execute(
                    "SELECT generation, reset_fence_generation FROM chat_user_gates WHERE user_id = ?;",
                    (user_id,),
                ).fetchone()
                assert updated is not None
                conn.commit()
                return int(updated["generation"]), int(updated["reset_fence_generation"])
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()

    def activate_chat_reset_ownership(
        self,
        user_id: str,
        *,
        operation_id: str,
        claim_generation: int,
        worker_id: str,
        expected_reset_fence_generation: int,
        lease_expires_at: str = "",
        activation_auth: ResetActivationAuthorization | None = None,
        activation_verifier: Callable[[ResetActivationAuthorization], bool] | None = None,
    ) -> ResetChatFenceClaim:
        """Stage D: Grant reset-side chat permissions only after verified Stage C clinical activation."""
        verifier = activation_verifier or self._activation_verifier
        if (
            activation_auth is None
            or not activation_auth.activation_token
            or activation_auth.user_id != user_id
            or activation_auth.operation_id != operation_id
            or activation_auth.worker_id != worker_id
            or activation_auth.claim_generation != claim_generation
            or verifier is None
            or not verifier(activation_auth)
        ):
            raise StaleResetClaimDomainError(
                "Valid, unexpired clinical Stage C activation authorization is required for Stage D."
            )

        self._ensure_schema()
        conn = self._open_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if not verifier(activation_auth):
                    raise StaleResetClaimDomainError(
                        "Clinical Stage C activation expired or was superseded before chat activation."
                    )
                now_iso = self._now_iso()
                cursor = conn.execute(
                    """
                    UPDATE chat_user_gates
                    SET active_reset_state = 'ACTIVE',
                        active_reset_worker_id = ?,
                        pending_reset_worker_id = NULL,
                        reset_fence_generation = reset_fence_generation + 1,
                        active_reset_lease_expires_at = ?,
                        updated_at = ?
                    WHERE user_id = ?
                      AND admission_closed = 1
                      AND active_operation_id = ?
                      AND active_reset_state = 'REVOKED'
                      AND pending_reset_worker_id = ?
                      AND active_reset_claim_generation = ?
                      AND reset_fence_generation = ?;
                    """,
                    (
                        worker_id,
                        lease_expires_at or None,
                        now_iso,
                        user_id,
                        operation_id,
                        worker_id,
                        claim_generation,
                        expected_reset_fence_generation,
                    ),
                )
                if cursor.rowcount != 1:
                    raise StaleResetClaimDomainError(
                        "Cannot activate chat reset ownership: revocation was superseded or incomplete."
                    )
                # Final clinical re-check inside chat BEGIN IMMEDIATE before commit closes
                # the cross-DB race window where Stage A/expiration ran concurrently.
                if not verifier(activation_auth):
                    raise StaleResetClaimDomainError(
                        "Clinical Stage C activation was superseded or expired prior to Stage D commit."
                    )
                updated = conn.execute(
                    "SELECT generation, reset_fence_generation FROM chat_user_gates WHERE user_id = ?;",
                    (user_id,),
                ).fetchone()
                assert updated is not None
                conn.commit()
                return ResetChatFenceClaim(
                    operation_id=operation_id,
                    user_id=user_id,
                    worker_id=worker_id,
                    claim_generation=claim_generation,
                    chat_generation=int(updated["generation"]),
                    reset_fence_generation=int(updated["reset_fence_generation"]),
                    lease_expires_at=lease_expires_at,
                )
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()

    def reopen_gate_after_reset(
        self,
        completion_auth: ResetCompletionAuthorization,
        *,
        chat_generation: int | None = None,
        reset_fence_generation: int | None = None,
        clinical_verifier: Callable[[ResetCompletionAuthorization], bool] | None = None,
    ) -> None:
        """Reopen chat admission strictly with a verified clinical completion authorization."""
        if not completion_auth.completion_token or completion_auth.claim_generation < 1:
            raise StaleResetClaimDomainError(
                "Valid completion authorization is required to reopen the chat gate."
            )
        verifier = clinical_verifier or self._clinical_verifier
        if verifier is None or not verifier(completion_auth):
            raise StaleResetClaimDomainError(
                "Completion authorization is missing or rejected by clinical database."
            )

        self._ensure_schema()
        conn = self._open_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                now_iso = self._now_iso()
                cursor = conn.execute(
                    """
                    UPDATE chat_user_gates
                    SET admission_closed = 0,
                        generation = generation + 1,
                        reset_fence_generation = reset_fence_generation + 1,
                        active_reset_state = 'NONE',
                        active_operation_id = NULL,
                        active_reset_claim_generation = NULL,
                        active_reset_worker_id = NULL,
                        pending_reset_worker_id = NULL,
                        active_reset_lease_expires_at = NULL,
                        closed_at = NULL,
                        updated_at = ?
                    WHERE user_id = ?
                      AND admission_closed = 1
                      AND active_reset_state = 'ACTIVE'
                      AND active_operation_id = ?
                      AND active_reset_claim_generation = ?
                      AND active_reset_worker_id = ?
                      AND (? IS NULL OR generation = ?)
                      AND (? IS NULL OR reset_fence_generation = ?);
                    """,
                    (
                        now_iso,
                        completion_auth.user_id,
                        completion_auth.operation_id,
                        completion_auth.claim_generation,
                        completion_auth.worker_id,
                        chat_generation,
                        chat_generation,
                        reset_fence_generation,
                        reset_fence_generation,
                    ),
                )
                if cursor.rowcount != 1:
                    raise StaleResetClaimDomainError(
                        "Cannot reopen chat gate: reset ownership is no longer active or already completed."
                    )
                conn.execute(
                    "DELETE FROM chat_write_permits WHERE user_id = ? AND state != 'ACTIVE';",
                    (completion_auth.user_id,),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()

    def list_closed_gate_operations(self) -> list[tuple[str, str]]:
        """List (user_id, active_operation_id) pairs whose chat gate is currently closed."""
        if not self.db_path.is_file():
            return []
        self._ensure_schema()
        conn = self._open_conn()
        try:
            rows = conn.execute(
                "SELECT user_id, active_operation_id FROM chat_user_gates "
                "WHERE admission_closed = 1 AND active_operation_id IS NOT NULL;"
            ).fetchall()
            return [(str(r["user_id"]), str(r["active_operation_id"])) for r in rows]
        finally:
            conn.close()

    def reconcile_completed_gate(
        self,
        completion_auth: ResetCompletionAuthorization,
        *,
        clinical_verifier: Callable[[ResetCompletionAuthorization], bool] | None = None,
    ) -> bool:
        """Self-heal a closed chat gate whose operation already committed COMPLETED in clinical DB."""
        verifier = clinical_verifier or self._clinical_verifier
        if verifier is None or not verifier(completion_auth):
            raise StaleResetClaimDomainError(
                "Cannot reconcile chat gate without verified clinical completion authorization."
            )
        self._ensure_schema()
        conn = self._open_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                now_iso = self._now_iso()
                cursor = conn.execute(
                    """
                    UPDATE chat_user_gates
                    SET admission_closed = 0,
                        generation = generation + 1,
                        reset_fence_generation = reset_fence_generation + 1,
                        active_reset_state = 'NONE',
                        active_operation_id = NULL,
                        active_reset_claim_generation = NULL,
                        active_reset_worker_id = NULL,
                        pending_reset_worker_id = NULL,
                        active_reset_lease_expires_at = NULL,
                        closed_at = NULL,
                        updated_at = ?
                    WHERE user_id = ?
                      AND admission_closed = 1
                      AND active_operation_id = ?;
                    """,
                    (now_iso, completion_auth.user_id, completion_auth.operation_id),
                )
                conn.execute(
                    "DELETE FROM chat_write_permits WHERE user_id = ? AND state != 'ACTIVE';",
                    (completion_auth.user_id,),
                )
                conn.commit()
                return cursor.rowcount == 1
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()

"""Chat-database-native fencing gates, writer permits, and reset claims for ADK SQLite."""

from __future__ import annotations

import datetime
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any

from database.models import ChatWritePermit, ResetChatFenceClaim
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
    active_operation_id TEXT,
    active_reset_claim_generation INTEGER,
    active_reset_worker_id TEXT,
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


def ensure_chat_fence_schema_sync(connection: sqlite3.Connection) -> None:
    """Create chat fencing tables and index idempotently on a sqlite3 connection."""
    for statement in CHAT_FENCE_DDL_STATEMENTS:
        connection.execute(statement)


async def ensure_chat_fence_schema_async(db: Any) -> None:
    """Create chat fencing tables and index idempotently on an aiosqlite connection."""
    for statement in CHAT_FENCE_DDL_STATEMENTS:
        await db.execute(statement)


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

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    async with db.execute(
        "SELECT state, generation, expires_at FROM chat_write_permits "
        "WHERE permit_id = ? AND user_id = ?;",
        (permit.permit_id, user_id),
    ) as cursor:
        permit_row = await cursor.fetchone()

    if (
        permit_row is None
        or permit_row["state"] != "ACTIVE"
        or int(permit_row["generation"]) != permit.generation
        or str(permit_row["expires_at"]) <= now_iso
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
    """Verify inside an active BEGIN IMMEDIATE transaction that the reset worker holds the chat fence."""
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
        SELECT admission_closed, generation, active_operation_id,
               active_reset_claim_generation, active_reset_worker_id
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
    if int(gate_row["admission_closed"]) != 1:
        raise StaleResetClaimDomainError(
            "Chat reset gate is not closed for reset deletion."
        )
    if (
        gate_row["active_operation_id"] != claim.operation_id
        or gate_row["active_reset_claim_generation"] is None
        or int(gate_row["active_reset_claim_generation"]) != claim.claim_generation
        or gate_row["active_reset_worker_id"] != claim.worker_id
        or int(gate_row["generation"]) != claim.chat_generation
    ):
        raise StaleResetClaimDomainError(
            "Reset worker chat fence claim was superseded or invalidated."
        )


class ChatFenceStore:
    """Thread-safe SQLite store managing chat DB gates, permits, and reset claims."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._schema_lock = threading.Lock()
        self._schema_ready = False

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
                now = datetime.datetime.now(datetime.timezone.utc)
                now_iso = now.isoformat()
                expires_iso = (
                    now + datetime.timedelta(seconds=max(0.05, ttl_seconds))
                ).isoformat()
                conn.execute(
                    """
                    INSERT OR IGNORE INTO chat_user_gates (
                        user_id, admission_closed, generation, active_operation_id,
                        active_reset_claim_generation, active_reset_worker_id,
                        closed_at, updated_at
                    ) VALUES (?, 0, 1, NULL, NULL, NULL, NULL, ?);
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

                now = datetime.datetime.now(datetime.timezone.utc)
                now_iso = now.isoformat()
                expires_iso = (
                    now + datetime.timedelta(seconds=max(0.05, ttl_seconds))
                ).isoformat()
                cursor = conn.execute(
                    """
                    UPDATE chat_write_permits
                    SET heartbeat_at = ?, expires_at = ?
                    WHERE permit_id = ?
                      AND user_id = ?
                      AND generation = ?
                      AND state = 'ACTIVE'
                      AND expires_at > ?;
                    """,
                    (
                        now_iso,
                        expires_iso,
                        permit.permit_id,
                        permit.user_id,
                        permit.generation,
                        now_iso,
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
                now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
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
                now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
                conn.execute(
                    """
                    UPDATE chat_write_permits
                    SET state = 'EXPIRED', released_at = ?
                    WHERE user_id = ? AND state = 'ACTIVE' AND expires_at <= ?;
                    """,
                    (now_iso, user_id, now_iso),
                )
                cnt = int(
                    conn.execute(
                        """
                        SELECT COUNT(*) FROM chat_write_permits
                        WHERE user_id = ? AND state = 'ACTIVE' AND expires_at > ?;
                        """,
                        (user_id, now_iso),
                    ).fetchone()[0]
                )
                conn.commit()
                return cnt
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()

    def close_gate_for_reset(
        self,
        user_id: str,
        *,
        operation_id: str,
        claim_generation: int,
        worker_id: str,
    ) -> ResetChatFenceClaim:
        """Atomically close chat admission, invalidate prior generation, and propagate reset claim."""
        self._ensure_schema()
        conn = self._open_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
                conn.execute(
                    """
                    INSERT OR IGNORE INTO chat_user_gates (
                        user_id, admission_closed, generation, active_operation_id,
                        active_reset_claim_generation, active_reset_worker_id,
                        closed_at, updated_at
                    ) VALUES (?, 0, 1, NULL, NULL, NULL, NULL, ?);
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
                existing_worker = row["active_reset_worker_id"]
                if (
                    existing_op == operation_id
                    and existing_claim_gen is not None
                ):
                    if claim_generation < int(existing_claim_gen):
                        raise StaleResetClaimDomainError(
                            "Reset worker claim generation is older than active chat fence generation."
                        )
                    if (
                        claim_generation == int(existing_claim_gen)
                        and existing_worker != worker_id
                    ):
                        raise StaleResetClaimDomainError(
                            "Chat reset fence is already owned by another worker at this generation."
                        )

                conn.execute(
                    """
                    UPDATE chat_user_gates
                    SET admission_closed = 1,
                        generation = CASE WHEN admission_closed = 0 THEN generation + 1 ELSE generation END,
                        active_operation_id = ?,
                        active_reset_claim_generation = ?,
                        active_reset_worker_id = ?,
                        closed_at = COALESCE(closed_at, ?),
                        updated_at = ?
                    WHERE user_id = ?;
                    """,
                    (
                        operation_id,
                        claim_generation,
                        worker_id,
                        now_iso,
                        now_iso,
                        user_id,
                    ),
                )
                updated = conn.execute(
                    "SELECT generation FROM chat_user_gates WHERE user_id = ?;",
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
                )
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()

    def reopen_gate_after_reset(
        self,
        user_id: str,
        *,
        operation_id: str,
        claim_generation: int,
        worker_id: str,
    ) -> None:
        """Reopen chat admission strictly for the active reset claim owner and bump generation."""
        self._ensure_schema()
        conn = self._open_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
                cursor = conn.execute(
                    """
                    UPDATE chat_user_gates
                    SET admission_closed = 0,
                        generation = generation + 1,
                        active_operation_id = NULL,
                        active_reset_claim_generation = NULL,
                        active_reset_worker_id = NULL,
                        closed_at = NULL,
                        updated_at = ?
                    WHERE user_id = ?
                      AND admission_closed = 1
                      AND active_operation_id = ?
                      AND active_reset_claim_generation = ?
                      AND active_reset_worker_id = ?;
                    """,
                    (
                        now_iso,
                        user_id,
                        operation_id,
                        claim_generation,
                        worker_id,
                    ),
                )
                if cursor.rowcount != 1:
                    raise StaleResetClaimDomainError(
                        "Cannot reopen chat gate: reset worker claim is stale or no longer owns the gate."
                    )
                conn.execute(
                    "DELETE FROM chat_write_permits WHERE user_id = ? AND state != 'ACTIVE';",
                    (user_id,),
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

    def reconcile_completed_gate(self, user_id: str, *, operation_id: str) -> bool:
        """Self-heal a closed chat gate whose operation already committed COMPLETED in clinical DB."""
        self._ensure_schema()
        conn = self._open_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
                cursor = conn.execute(
                    """
                    UPDATE chat_user_gates
                    SET admission_closed = 0,
                        generation = generation + 1,
                        active_operation_id = NULL,
                        active_reset_claim_generation = NULL,
                        active_reset_worker_id = NULL,
                        closed_at = NULL,
                        updated_at = ?
                    WHERE user_id = ?
                      AND admission_closed = 1
                      AND active_operation_id = ?;
                    """,
                    (now_iso, user_id, operation_id),
                )
                conn.execute(
                    "DELETE FROM chat_write_permits WHERE user_id = ? AND state != 'ACTIVE';",
                    (user_id,),
                )
                conn.commit()
                return cursor.rowcount == 1
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()

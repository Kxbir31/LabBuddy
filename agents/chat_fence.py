"""Chat-database-native fencing gates, writer permits, and reset claims for ADK SQLite."""

from __future__ import annotations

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

_DB_NOW_ISO_SQL = "strftime('%Y-%m-%dT%H:%M:%f+00:00', unixepoch('now', 'subsec'), 'unixepoch', 'subsec')"
_DB_OFFSET_ISO_SQL = "strftime('%Y-%m-%dT%H:%M:%f+00:00', unixepoch('now', 'subsec') + ?, 'unixepoch', 'subsec')"
_DB_EXPIRY_VALID_EXPR = (
    "unixepoch({col}, 'subsec') > unixepoch('now', 'subsec')"
)


def ensure_chat_fence_schema_sync(connection: sqlite3.Connection) -> None:
    """Create chat fencing tables and columns idempotently on a sqlite3 connection."""
    for statement in CHAT_FENCE_DDL_STATEMENTS:
        connection.execute(statement)
    cols = {
        r[1]
        for r in connection.execute("PRAGMA table_info(chat_user_gates);").fetchall()
    }
    if "active_reset_lease_expires_at" not in cols:
        connection.execute(
            "ALTER TABLE chat_user_gates ADD COLUMN active_reset_lease_expires_at TEXT;"
        )


async def ensure_chat_fence_schema_async(db: Any) -> None:
    """Create chat fencing tables and columns idempotently on an aiosqlite connection."""
    for statement in CHAT_FENCE_DDL_STATEMENTS:
        await db.execute(statement)
    async with db.execute("PRAGMA table_info(chat_user_gates);") as cursor:
        cols = {row[1] for row in await cursor.fetchall()}
    if "active_reset_lease_expires_at" not in cols:
        await db.execute(
            "ALTER TABLE chat_user_gates ADD COLUMN active_reset_lease_expires_at TEXT;"
        )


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
    """Verify inside an active BEGIN IMMEDIATE transaction that reset claim ownership & lease hold."""
    if claim is None:
        raise StaleResetClaimDomainError(
            "Reset fence claim is required for destructive chat operations."
        )
    if claim.user_id != user_id:
        raise StaleResetClaimDomainError(
            "Reset fence claim does not match target user."
        )

    async with db.execute(
        f"""
        SELECT admission_closed, generation, active_operation_id,
               active_reset_claim_generation, active_reset_worker_id,
               active_reset_lease_expires_at,
               CASE
                 WHEN active_reset_lease_expires_at IS NOT NULL
                  AND {_DB_EXPIRY_VALID_EXPR.format(col='active_reset_lease_expires_at')}
                 THEN 1 ELSE 0
               END AS lease_valid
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
        or not gate_row["active_reset_lease_expires_at"]
        or gate_row["active_reset_lease_expires_at"] != claim.lease_expires_at
        or int(gate_row["lease_valid"]) != 1
    ):
        raise StaleResetClaimDomainError(
            "Reset worker chat fence claim was superseded, unpropagated, or expired."
        )


class ChatFenceStore:
    """Thread-safe SQLite store managing chat DB gates, permits, and mirrored reset leases."""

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

    def _recheck_lease_before_commit(
        self, conn: sqlite3.Connection, lease_expires_at: str
    ) -> None:
        """Revalidate mirrored lease expiry against SQLite DB current time before commit."""
        row = conn.execute(
            f"SELECT CASE WHEN {_DB_EXPIRY_VALID_EXPR.format(col='?')} THEN 1 ELSE 0 END AS ok;",
            (lease_expires_at,),
        ).fetchone()
        if row is None or int(row["ok"]) != 1:
            raise StaleResetClaimDomainError(
                "Reset chat lease expired before commit boundary."
            )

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
                        user_id, admission_closed, generation, active_operation_id,
                        active_reset_claim_generation, active_reset_worker_id,
                        active_reset_lease_expires_at, closed_at, updated_at
                    ) VALUES (?, 0, 1, NULL, NULL, NULL, NULL, NULL, ?);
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

    def close_gate_for_reset(
        self,
        user_id: str,
        *,
        operation_id: str,
        claim_generation: int,
        worker_id: str,
        lease_expires_at: str,
    ) -> ResetChatFenceClaim:
        """Close chat admission and propagate monotonic clinical claim generation + expiry."""
        self._ensure_schema()
        conn = self._open_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if not lease_expires_at:
                    raise StaleResetClaimDomainError(
                        "Cannot propagate empty reset lease expiry to chat database."
                    )
                self._recheck_lease_before_commit(conn, lease_expires_at)

                now_iso = conn.execute(f"SELECT {_DB_NOW_ISO_SQL};").fetchone()[0]
                conn.execute(
                    """
                    INSERT OR IGNORE INTO chat_user_gates (
                        user_id, admission_closed, generation, active_operation_id,
                        active_reset_claim_generation, active_reset_worker_id,
                        active_reset_lease_expires_at, closed_at, updated_at
                    ) VALUES (?, 0, 1, NULL, NULL, NULL, NULL, NULL, ?);
                    """,
                    (user_id, now_iso),
                )
                row = conn.execute(
                    f"""
                    SELECT admission_closed, generation, active_operation_id,
                           active_reset_claim_generation, active_reset_worker_id,
                           active_reset_lease_expires_at,
                           CASE
                             WHEN active_reset_lease_expires_at IS NOT NULL
                              AND {_DB_EXPIRY_VALID_EXPR.format(col='active_reset_lease_expires_at')}
                             THEN 1 ELSE 0
                           END AS existing_lease_valid
                    FROM chat_user_gates
                    WHERE user_id = ?;
                    """,
                    (user_id,),
                ).fetchone()
                assert row is not None

                existing_op = row["active_operation_id"]
                existing_claim_gen = row["active_reset_claim_generation"]
                existing_worker = row["active_reset_worker_id"]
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
                    if claim_generation < existing_gen_int:
                        raise StaleResetClaimDomainError(
                            "Reset worker claim generation is older than active chat fence generation."
                        )
                    if claim_generation == existing_gen_int:
                        if existing_worker != worker_id:
                            raise StaleResetClaimDomainError(
                                "Chat reset fence is already owned by another worker at this generation."
                            )
                        if int(row["existing_lease_valid"]) != 1:
                            raise StaleResetClaimDomainError(
                                "Cannot extend an expired chat reset claim without a newer generation."
                            )

                conn.execute(
                    """
                    UPDATE chat_user_gates
                    SET admission_closed = 1,
                        generation = CASE WHEN admission_closed = 0 THEN generation + 1 ELSE generation END,
                        active_operation_id = ?,
                        active_reset_claim_generation = ?,
                        active_reset_worker_id = ?,
                        active_reset_lease_expires_at = ?,
                        closed_at = COALESCE(closed_at, ?),
                        updated_at = ?
                    WHERE user_id = ?;
                    """,
                    (
                        operation_id,
                        claim_generation,
                        worker_id,
                        lease_expires_at,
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
                self._recheck_lease_before_commit(conn, lease_expires_at)
                conn.commit()
                return ResetChatFenceClaim(
                    operation_id=operation_id,
                    user_id=user_id,
                    worker_id=worker_id,
                    claim_generation=claim_generation,
                    chat_generation=int(updated["generation"]),
                    lease_expires_at=lease_expires_at,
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
        lease_expires_at: str | None = None,
        chat_generation: int | None = None,
    ) -> None:
        """Reopen chat admission strictly for the active, unexpired reset claim owner."""
        self._ensure_schema()
        conn = self._open_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    f"""
                    SELECT admission_closed, generation, active_operation_id,
                           active_reset_claim_generation, active_reset_worker_id,
                           active_reset_lease_expires_at,
                           CASE
                             WHEN active_reset_lease_expires_at IS NOT NULL
                              AND {_DB_EXPIRY_VALID_EXPR.format(col='active_reset_lease_expires_at')}
                             THEN 1 ELSE 0
                           END AS lease_valid
                    FROM chat_user_gates
                    WHERE user_id = ?;
                    """,
                    (user_id,),
                ).fetchone()
                if (
                    row is None
                    or int(row["admission_closed"]) != 1
                    or row["active_operation_id"] != operation_id
                    or row["active_reset_claim_generation"] is None
                    or int(row["active_reset_claim_generation"]) != claim_generation
                    or row["active_reset_worker_id"] != worker_id
                    or not row["active_reset_lease_expires_at"]
                    or int(row["lease_valid"]) != 1
                    or (
                        lease_expires_at is not None
                        and row["active_reset_lease_expires_at"] != lease_expires_at
                    )
                    or (
                        chat_generation is not None
                        and int(row["generation"]) != chat_generation
                    )
                ):
                    raise StaleResetClaimDomainError(
                        "Cannot reopen chat gate: reset claim is stale, unpropagated, or expired."
                    )

                mirrored_expiry = str(row["active_reset_lease_expires_at"])
                now_iso = conn.execute(f"SELECT {_DB_NOW_ISO_SQL};").fetchone()[0]
                cursor = conn.execute(
                    f"""
                    UPDATE chat_user_gates
                    SET admission_closed = 0,
                        generation = generation + 1,
                        active_operation_id = NULL,
                        active_reset_claim_generation = NULL,
                        active_reset_worker_id = NULL,
                        active_reset_lease_expires_at = NULL,
                        closed_at = NULL,
                        updated_at = ?
                    WHERE user_id = ?
                      AND admission_closed = 1
                      AND active_operation_id = ?
                      AND active_reset_claim_generation = ?
                      AND active_reset_worker_id = ?
                      AND active_reset_lease_expires_at = ?
                      AND {_DB_EXPIRY_VALID_EXPR.format(col='active_reset_lease_expires_at')};
                    """,
                    (
                        now_iso,
                        user_id,
                        operation_id,
                        claim_generation,
                        worker_id,
                        mirrored_expiry,
                    ),
                )
                if cursor.rowcount != 1:
                    raise StaleResetClaimDomainError(
                        "Cannot reopen chat gate: reset worker claim lost ownership or expired."
                    )
                conn.execute(
                    "DELETE FROM chat_write_permits WHERE user_id = ? AND state != 'ACTIVE';",
                    (user_id,),
                )
                self._recheck_lease_before_commit(conn, mirrored_expiry)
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
                now_iso = conn.execute(f"SELECT {_DB_NOW_ISO_SQL};").fetchone()[0]
                cursor = conn.execute(
                    """
                    UPDATE chat_user_gates
                    SET admission_closed = 0,
                        generation = generation + 1,
                        active_operation_id = NULL,
                        active_reset_claim_generation = NULL,
                        active_reset_worker_id = NULL,
                        active_reset_lease_expires_at = NULL,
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

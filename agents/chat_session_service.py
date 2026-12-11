"""Persistent SQLite-backed ADK SessionService isolated from the clinical database."""

import datetime
import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from google.adk.events import Event
from google.adk.sessions import BaseSessionService, Session
from google.adk.sessions.base_session_service import (
    GetSessionConfig,
    ListSessionsResponse,
)

from database.connection import enable_wal_mode, open_connection

CREATE_ADK_SESSIONS_TABLE = """
CREATE TABLE IF NOT EXISTS adk_sessions (
    app_name TEXT NOT NULL,
    user_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    state_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(state_json)),
    created_at TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (app_name, user_id, session_id)
);
"""

CREATE_ADK_EVENTS_TABLE = """
CREATE TABLE IF NOT EXISTS adk_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    app_name TEXT NOT NULL,
    user_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    event_json TEXT NOT NULL CHECK (json_valid(event_json)),
    timestamp REAL NOT NULL,
    FOREIGN KEY (app_name, user_id, session_id)
        REFERENCES adk_sessions(app_name, user_id, session_id) ON DELETE CASCADE
);
"""

CREATE_ADK_EVENTS_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_adk_events_session "
    "ON adk_events(app_name, user_id, session_id, id ASC);"
)


class SqliteAdkSessionService(BaseSessionService):
    """Persistent ADK SessionService storing conversation sessions in SQLite."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        conn = open_connection(self.db_path)
        try:
            with conn:
                conn.execute(CREATE_ADK_SESSIONS_TABLE)
                conn.execute(CREATE_ADK_EVENTS_TABLE)
                conn.execute(CREATE_ADK_EVENTS_INDEX)
            enable_wal_mode(conn)
        finally:
            conn.close()

    async def create_session(
        self,
        *,
        app_name: str,
        user_id: str,
        state: dict[str, Any] | None = None,
        session_id: str | None = None,
    ) -> Session:
        sid = session_id or uuid.uuid4().hex
        now_ts = time.time()
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        clean_state = dict(state or {})

        conn = open_connection(self.db_path)
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO adk_sessions (
                        app_name, user_id, session_id, state_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (app_name, user_id, sid, json.dumps(clean_state), now_iso, now_ts),
                )
        finally:
            conn.close()

        return Session(
            id=sid,
            app_name=app_name,
            user_id=user_id,
            state=clean_state,
            events=[],
            last_update_time=now_ts,
        )

    async def get_session(
        self,
        *,
        app_name: str,
        user_id: str,
        session_id: str,
        config: GetSessionConfig | None = None,
    ) -> Session | None:
        conn = open_connection(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT * FROM adk_sessions
                WHERE app_name = ? AND user_id = ? AND session_id = ?;
                """,
                (app_name, user_id, session_id),
            ).fetchone()
            if row is None:
                return None

            ev_rows = conn.execute(
                """
                SELECT event_json FROM adk_events
                WHERE app_name = ? AND user_id = ? AND session_id = ?
                ORDER BY id ASC;
                """,
                (app_name, user_id, session_id),
            ).fetchall()
            events = [Event.model_validate_json(r["event_json"]) for r in ev_rows]

            if config is not None:
                if config.after_timestamp is not None:
                    events = [
                        e for e in events if e.timestamp >= config.after_timestamp
                    ]
                if config.num_recent_events is not None:
                    events = events[-config.num_recent_events :]

            return Session(
                id=row["session_id"],
                app_name=row["app_name"],
                user_id=row["user_id"],
                state=json.loads(row["state_json"]),
                events=events,
                last_update_time=float(row["updated_at"]),
            )
        finally:
            conn.close()

    async def list_sessions(
        self, *, app_name: str, user_id: str | None = None
    ) -> ListSessionsResponse:
        conn = open_connection(self.db_path)
        try:
            if user_id is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM adk_sessions
                    WHERE app_name = ? AND user_id = ?
                    ORDER BY updated_at DESC;
                    """,
                    (app_name, user_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM adk_sessions WHERE app_name = ? ORDER BY updated_at DESC;",
                    (app_name,),
                ).fetchall()
            sessions = [
                Session(
                    id=r["session_id"],
                    app_name=r["app_name"],
                    user_id=r["user_id"],
                    state=json.loads(r["state_json"]),
                    events=[],
                    last_update_time=float(r["updated_at"]),
                )
                for r in rows
            ]
            return ListSessionsResponse(sessions=sessions)
        finally:
            conn.close()

    async def delete_session(
        self, *, app_name: str, user_id: str, session_id: str
    ) -> None:
        conn = open_connection(self.db_path)
        try:
            with conn:
                conn.execute(
                    """
                    DELETE FROM adk_sessions
                    WHERE app_name = ? AND user_id = ? AND session_id = ?;
                    """,
                    (app_name, user_id, session_id),
                )
        finally:
            conn.close()

    async def append_event(self, session: Session, event: Event) -> Event:
        event = await super().append_event(session=session, event=event)
        if event.partial:
            return event

        now_ts = event.timestamp or time.time()
        session.last_update_time = now_ts
        conn = open_connection(self.db_path)
        try:
            with conn:
                conn.execute(
                    """
                    UPDATE adk_sessions
                    SET state_json = ?, updated_at = ?
                    WHERE app_name = ? AND user_id = ? AND session_id = ?;
                    """,
                    (
                        json.dumps(session.state),
                        now_ts,
                        session.app_name,
                        session.user_id,
                        session.id,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO adk_events (
                        app_name, user_id, session_id, event_id, event_json, timestamp
                    ) VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (
                        session.app_name,
                        session.user_id,
                        session.id,
                        event.id,
                        event.model_dump_json(),
                        now_ts,
                    ),
                )
        finally:
            conn.close()
        return event

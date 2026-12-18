"""Public-API ADK session wrapper that sanitizes overridden model events before Runner execution."""

from __future__ import annotations

from typing import Any

from google.adk.events import Event
from google.adk.sessions import BaseSessionService, Session
from google.adk.sessions.base_session_service import (
    GetSessionConfig,
    ListSessionsResponse,
)
from google.genai import types
from typing_extensions import override


def sanitize_adk_session(session: Session) -> Session:
    """Return a copy of session with overridden model text events replaced by safe text.

    Preserves event IDs, timestamps, invocation IDs, session.last_update_time,
    user messages, and valid tool-call/tool-response events while ensuring
    ungrounded model text cannot contaminate subsequent LLM turns.
    """
    overrides = session.state.get("safe_overrides", {})
    if not isinstance(overrides, dict) or not overrides:
        return session

    sanitized_events: list[Event] = []
    changed = False
    for ev in session.events:
        if (
            ev.id in overrides
            and ev.content is not None
            and ev.content.role == "model"
            and ev.content.parts
        ):
            replacement = str(overrides[ev.id])
            non_text_parts = [
                part for part in ev.content.parts if getattr(part, "text", None) is None
            ]
            new_parts = list(non_text_parts)
            if replacement.strip():
                new_parts.append(types.Part(text=replacement))
            if not new_parts:
                changed = True
                continue
            new_content = ev.content.model_copy(update={"parts": new_parts})
            sanitized_events.append(ev.model_copy(update={"content": new_content}))
            changed = True
        else:
            sanitized_events.append(ev)

    if not changed:
        return session
    return session.model_copy(update={"events": sanitized_events})


class SanitizedSessionService(BaseSessionService):
    """Delegating BaseSessionService that applies safe_overrides on get_session."""

    def __init__(self, inner: BaseSessionService) -> None:
        self._inner = inner

    @property
    def inner(self) -> BaseSessionService:
        """Return the wrapped persistent ADK session service."""
        return self._inner

    @override
    async def create_session(
        self,
        *,
        app_name: str,
        user_id: str,
        state: dict[str, Any] | None = None,
        session_id: str | None = None,
    ) -> Session:
        return await self._inner.create_session(
            app_name=app_name,
            user_id=user_id,
            state=state,
            session_id=session_id,
        )

    @override
    async def get_session(
        self,
        *,
        app_name: str,
        user_id: str,
        session_id: str,
        config: GetSessionConfig | None = None,
    ) -> Session | None:
        session = await self._inner.get_session(
            app_name=app_name,
            user_id=user_id,
            session_id=session_id,
            config=config,
        )
        if session is None:
            return None
        return sanitize_adk_session(session)

    @override
    async def list_sessions(
        self,
        *,
        app_name: str,
        user_id: str | None = None,
    ) -> ListSessionsResponse:
        return await self._inner.list_sessions(app_name=app_name, user_id=user_id)

    @override
    async def delete_session(
        self,
        *,
        app_name: str,
        user_id: str,
        session_id: str,
    ) -> None:
        await self._inner.delete_session(
            app_name=app_name,
            user_id=user_id,
            session_id=session_id,
        )

    @override
    async def append_event(self, session: Session, event: Event) -> Event:
        return await self._inner.append_event(session, event)

    async def append_events(
        self, session: Session, events: list[Event]
    ) -> list[Event]:
        if hasattr(self._inner, "append_events"):
            return await self._inner.append_events(session, events)
        appended: list[Event] = []
        for ev in events:
            appended.append(await self._inner.append_event(session, ev))
        return appended

    async def get_user_state(self, *, app_name: str, user_id: str) -> dict[str, Any]:
        if hasattr(self._inner, "get_user_state"):
            return await self._inner.get_user_state(app_name=app_name, user_id=user_id)
        return {}

    async def flush(self) -> None:
        if hasattr(self._inner, "flush"):
            await self._inner.flush()

    async def flush_session(self, *, app_name: str, user_id: str, session_id: str) -> None:
        if hasattr(self._inner, "flush_session"):
            await self._inner.flush_session(
                app_name=app_name, user_id=user_id, session_id=session_id
            )

    async def close(self) -> None:
        if hasattr(self._inner, "close"):
            await self._inner.close()

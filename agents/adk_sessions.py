"""Fail-closed ADK session sanitization and before-model history enforcement.

Model-generated text events are untrusted by default. Only exact event IDs recorded
in `session.state["trusted_model_event_ids"]` after successful grounding validation,
or explicit safe replacements in `session.state["safe_overrides"]`, may appear in
subsequent LLM requests (both across turns and within the same Runner invocation).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.events import Event
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.sessions import BaseSessionService, Session
from google.adk.sessions.base_session_service import (
    GetSessionConfig,
    ListSessionsResponse,
)
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types
from typing_extensions import override

from agents.chat_fence import (
    ChatFenceStore,
    assert_chat_reset_fence_in_tx,
    assert_chat_writer_fence_in_tx,
    ensure_chat_fence_schema_async,
)
from database.models import ChatWritePermit, ResetChatFenceClaim
from services.errors import (
    StaleMutationPermitDomainError,
    StaleResetClaimDomainError,
)

TRUSTED_MODEL_EVENT_IDS_KEY = "trusted_model_event_ids"
SAFE_OVERRIDES_KEY = "safe_overrides"


def get_trusted_model_event_ids(state: Mapping[str, Any] | None) -> set[str]:
    """Return the set of explicitly approved model event IDs from session state."""
    if not isinstance(state, Mapping):
        return set()
    raw = state.get(TRUSTED_MODEL_EVENT_IDS_KEY)
    if not isinstance(raw, list):
        return set()
    return {item for item in raw if isinstance(item, str) and item}


def get_safe_overrides(state: Mapping[str, Any] | None) -> dict[str, str]:
    """Return explicit safe replacement strings keyed by model event ID."""
    if not isinstance(state, Mapping):
        return {}
    raw = state.get(SAFE_OVERRIDES_KEY)
    if not isinstance(raw, dict):
        return {}
    return {
        k: str(v)
        for k, v in raw.items()
        if isinstance(k, str) and k and v is not None
    }


def _has_text_part(content: types.Content | None) -> bool:
    return bool(
        content
        and content.parts
        and any(getattr(part, "text", None) is not None for part in content.parts)
    )


def _has_nonempty_text_part(content: types.Content | None) -> bool:
    return bool(
        content
        and content.parts
        and any(
            getattr(part, "text", None) and part.text.strip()
            for part in content.parts
        )
    )


def _has_function_call(content: types.Content | None) -> bool:
    return bool(
        content
        and content.parts
        and any(getattr(part, "function_call", None) is not None for part in content.parts)
    )


def _extract_joined_text(content: types.Content | None) -> str:
    if not content or not content.parts:
        return ""
    return "".join(
        part.text for part in content.parts if getattr(part, "text", None) is not None
    ).strip()


def _extract_verbatim_text_parts(content: types.Content | None) -> tuple[str, ...]:
    if not content or not content.parts:
        return ()
    return tuple(
        part.text
        for part in content.parts
        if isinstance(getattr(part, "text", None), str)
    )


def _non_text_parts(content: types.Content) -> list[types.Part]:
    return [
        part for part in (content.parts or []) if getattr(part, "text", None) is None
    ]


def has_workflow_agent_state(event: Event) -> bool:
    """Return True when an event carries ADK workflow checkpoint/resume state."""
    actions = getattr(event, "actions", None)
    return actions is not None and getattr(actions, "agent_state", None) is not None


def sanitize_model_event(
    event: Event,
    trusted_ids: set[str],
    safe_overrides: dict[str, str],
) -> tuple[Event | None, bool]:
    """Apply fail-closed trust rules to a single ADK event.

    Returns (sanitized_event_or_none, changed). Non-model events and model events
    without text (e.g. pure function calls) are preserved unchanged.
    """
    content = event.content
    if content is None or content.role != "model":
        return event, False

    has_text = _has_text_part(content)
    has_transcription = bool(getattr(event, "output_transcription", None))
    if not has_text and not has_transcription:
        return event, False

    # Workflow checkpoint/resume events are never trusted as user-facing model text,
    # even if their ID appears in stale trusted_model_event_ids or safe_overrides.
    if has_workflow_agent_state(event):
        new_parts = _non_text_parts(content)
        updates: dict[str, Any] = {
            "content": content.model_copy(update={"parts": new_parts}) if new_parts else None
        }
        if has_transcription:
            updates["output_transcription"] = None
        return event.model_copy(update=updates), True

    # Explicit safe override takes precedence over trust (fail-closed).
    if event.id in safe_overrides:
        replacement = safe_overrides[event.id]
        new_parts = _non_text_parts(content)
        if replacement.strip():
            new_parts.append(types.Part(text=replacement))
        if not new_parts:
            return None, True
        new_content = content.model_copy(update={"parts": new_parts})
        updates: dict[str, Any] = {"content": new_content}
        if has_transcription:
            updates["output_transcription"] = None
        return event.model_copy(update=updates), True

    # Explicitly approved model event: preserve verbatim.
    if event.id in trusted_ids:
        return event, False

    # Default-deny: strip all unvalidated model text while preserving non-text parts
    # (such as function_call parts with their IDs and arguments).
    new_parts = _non_text_parts(content)
    if not new_parts:
        return None, True
    new_content = content.model_copy(update={"parts": new_parts})
    updates = {"content": new_content}
    if has_transcription:
        updates["output_transcription"] = None
    return event.model_copy(update=updates), True


def sanitize_adk_session(session: Session) -> Session:
    """Return a copy of session with all untrusted model text stripped or replaced.

    Preserves event IDs, timestamps, invocation IDs, session.last_update_time,
    user messages, and valid tool-call/tool-response events.
    """
    trusted_ids = get_trusted_model_event_ids(session.state)
    safe_overrides = get_safe_overrides(session.state)

    sanitized_events: list[Event] = []
    changed = False
    for ev in session.events:
        sanitized, ev_changed = sanitize_model_event(ev, trusted_ids, safe_overrides)
        if ev_changed:
            changed = True
        if sanitized is not None:
            sanitized_events.append(sanitized)

    if not changed:
        return session
    return session.model_copy(update={"events": sanitized_events})


def sanitize_llm_request_contents(
    callback_context: CallbackContext, llm_request: LlmRequest
) -> None:
    """Enforce fail-closed model-text trust on `llm_request.contents` right before LLM calls.

    Protects both subsequent turns and additional LLM calls within the same Runner
    invocation (e.g. model/tool/model cycles where new events have already been
    appended to the in-memory `session.events`).
    """
    contents = getattr(llm_request, "contents", None)
    if not contents:
        return

    session = callback_context.session
    trusted_ids = get_trusted_model_event_ids(session.state)
    safe_overrides = get_safe_overrides(session.state)

    model_ev_by_fc_id: dict[str, set[str]] = {}
    event_by_id: dict[str, Event] = {}
    allowed_raw_parts: set[tuple[str, ...]] = set()
    disallowed_stripped_texts: set[str] = set()

    for ev in session.events:
        ev_content = ev.content
        transcription = getattr(ev, "output_transcription", None)
        transcription_text = getattr(transcription, "text", None) if transcription else None
        if isinstance(transcription_text, str) and transcription_text.strip():
            disallowed_stripped_texts.add(transcription_text.strip())

        if ev_content is None or ev_content.role != "model" or not ev_content.parts:
            continue
        if _has_function_call(ev_content):
            if ev.id:
                event_by_id[ev.id] = ev
            for part in ev_content.parts:
                fc = getattr(part, "function_call", None)
                fc_id = getattr(fc, "id", None) if fc is not None else None
                if fc_id and ev.id:
                    model_ev_by_fc_id.setdefault(fc_id, set()).add(ev.id)
        elif _has_text_part(ev_content):
            orig_raw = _extract_verbatim_text_parts(ev_content)
            orig_stripped = _extract_joined_text(ev_content)
            if has_workflow_agent_state(ev):
                if orig_stripped:
                    disallowed_stripped_texts.add(orig_stripped)
            elif ev.id in safe_overrides:
                override_text = safe_overrides[ev.id]
                override_stripped = override_text.strip()
                if override_stripped:
                    allowed_raw_parts.add((override_text,))
                if orig_stripped and orig_stripped != override_stripped:
                    disallowed_stripped_texts.add(orig_stripped)
            elif ev.id in trusted_ids:
                if orig_stripped:
                    allowed_raw_parts.add(orig_raw)
            else:
                if orig_stripped:
                    disallowed_stripped_texts.add(orig_stripped)

    sanitized_contents: list[types.Content] = []
    for content in contents:
        if content.role != "model" or not content.parts:
            sanitized_contents.append(content)
            continue

        has_fc = _has_function_call(content)
        has_text = _has_text_part(content)
        if not has_text:
            sanitized_contents.append(content)
            continue

        if has_fc:
            matched_ev_ids: set[str] = set()
            has_unmatched_fc = False
            saw_fc = False
            for part in content.parts:
                fc = getattr(part, "function_call", None)
                if fc is None:
                    continue
                saw_fc = True
                fc_id = getattr(fc, "id", None)
                if not fc_id or fc_id not in model_ev_by_fc_id:
                    has_unmatched_fc = True
                    continue
                matched_ev_ids.update(model_ev_by_fc_id[fc_id])

            matched_ev: Event | None = None
            if saw_fc and not has_unmatched_fc and len(matched_ev_ids) == 1:
                matched_ev = event_by_id.get(next(iter(matched_ev_ids)))

            if matched_ev is not None and has_workflow_agent_state(matched_ev):
                kept_parts = _non_text_parts(content)
                if kept_parts:
                    sanitized_contents.append(content.model_copy(update={"parts": kept_parts}))
                continue
            if matched_ev is not None and matched_ev.id in safe_overrides:
                replacement = safe_overrides[matched_ev.id]
                new_parts = _non_text_parts(content)
                if replacement.strip():
                    new_parts.append(types.Part(text=replacement))
                if new_parts:
                    sanitized_contents.append(content.model_copy(update={"parts": new_parts}))
                continue
            if matched_ev is not None and matched_ev.id in trusted_ids:
                sanitized_contents.append(content)
                continue
            # Default-deny: remove untrusted/ambiguous text while preserving function_call parts.
            kept_parts = _non_text_parts(content)
            if kept_parts:
                sanitized_contents.append(content.model_copy(update={"parts": kept_parts}))
            continue

        # Pure-text model Content: require exact verbatim match to an allowed event
        # with no conflicting untrusted/overridden/transcribed event sharing the text.
        raw_parts = _extract_verbatim_text_parts(content)
        stripped_text = _extract_joined_text(content)
        if (
            stripped_text
            and raw_parts in allowed_raw_parts
            and stripped_text not in disallowed_stripped_texts
        ):
            sanitized_contents.append(content)
            continue

        # Unmatched, merged, transformed, or ambiguous model text: fail closed.
        kept_parts = _non_text_parts(content)
        if kept_parts:
            sanitized_contents.append(content.model_copy(update={"parts": kept_parts}))

    llm_request.contents = sanitized_contents


class FailClosedHistoryPlugin(BasePlugin):
    """ADK plugin enforcing fail-closed model-text trust before every LLM request."""

    def __init__(self) -> None:
        super().__init__(name="labbuddy_fail_closed_history")

    @override
    async def before_model_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest
    ) -> LlmResponse | None:
        sanitize_llm_request_contents(callback_context, llm_request)
        return None


class SanitizedSessionService(BaseSessionService):
    """Delegating BaseSessionService that enforces fail-closed sanitization on get_session."""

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


_ACTIVE_CHAT_WRITER_PERMIT: ContextVar[ChatWritePermit | None] = ContextVar(
    "labbuddy_active_chat_writer_permit", default=None
)
_ACTIVE_CHAT_RESET_CLAIM: ContextVar[ResetChatFenceClaim | None] = ContextVar(
    "labbuddy_active_chat_reset_claim", default=None
)
_ACTIVE_TX_FENCE: ContextVar[
    tuple[str, str, ChatWritePermit | ResetChatFenceClaim, bool] | None
] = ContextVar("labbuddy_active_chat_tx_fence", default=None)


@contextmanager
def bind_chat_writer_permit(permit: ChatWritePermit | None) -> Iterator[None]:
    """Bind a ChatWritePermit to the current async execution context."""
    token = _ACTIVE_CHAT_WRITER_PERMIT.set(permit)
    try:
        yield
    finally:
        _ACTIVE_CHAT_WRITER_PERMIT.reset(token)


@contextmanager
def bind_chat_reset_claim(claim: ResetChatFenceClaim | None) -> Iterator[None]:
    """Bind a ResetChatFenceClaim to the current async execution context."""
    token = _ACTIVE_CHAT_RESET_CLAIM.set(claim)
    try:
        yield
    finally:
        _ACTIVE_CHAT_RESET_CLAIM.reset(token)


async def _assert_chat_auth_in_tx(
    db: Any,
    *,
    mode: str,
    user_id: str,
    auth: ChatWritePermit | ResetChatFenceClaim,
) -> None:
    if mode == "writer":
        assert isinstance(auth, ChatWritePermit)
        await assert_chat_writer_fence_in_tx(db, user_id=user_id, permit=auth)
        return
    if mode == "reset":
        assert isinstance(auth, ResetChatFenceClaim)
        await assert_chat_reset_fence_in_tx(db, user_id=user_id, claim=auth)
        return
    raise StaleMutationPermitDomainError(f"Unsupported chat fence mode '{mode}'.")


class _FencedConnectionProxy:
    """Proxy wrapping an aiosqlite connection to validate chat fences inside BEGIN IMMEDIATE."""

    def __init__(
        self,
        conn: Any,
        *,
        mode: str,
        user_id: str,
        auth: ChatWritePermit | ResetChatFenceClaim,
    ) -> None:
        self._conn = conn
        self._mode = mode
        self._user_id = user_id
        self._auth = auth
        self._fence_verified = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    async def verify_fence_in_tx(self) -> None:
        await _assert_chat_auth_in_tx(
            self._conn,
            mode=self._mode,
            user_id=self._user_id,
            auth=self._auth,
        )
        self._fence_verified = True

    def execute(self, sql: str, parameters: Any = None) -> Any:
        normalized = " ".join(sql.strip().rstrip(";").upper().split())
        if normalized == "BEGIN IMMEDIATE":
            async def _begin_and_fence() -> Any:
                res = await (
                    self._conn.execute(sql, parameters)
                    if parameters is not None
                    else self._conn.execute(sql)
                )
                await self.verify_fence_in_tx()
                return res

            return _begin_and_fence()
        if parameters is not None:
            return self._conn.execute(sql, parameters)
        return self._conn.execute(sql)

    async def commit(self) -> None:
        if not self._fence_verified:
            raise StaleMutationPermitDomainError(
                "Chat database write attempted without transaction-scoped fence verification."
            )
        await self.verify_fence_in_tx()
        await self._conn.commit()

    async def rollback(self) -> None:
        await self._conn.rollback()


class FencedSqliteSessionService(SqliteSessionService):
    """Google ADK SqliteSessionService enforcing chat-DB fence checks inside BEGIN IMMEDIATE."""

    def __init__(self, db_path: str) -> None:
        super().__init__(db_path=db_path)
        self._fence_schema_ready = False
        self._fence_schema_lock = asyncio.Lock()
        self.fence_store: ChatFenceStore | None = (
            ChatFenceStore(Path(self._db_path))
            if self._db_path not in ("", ":memory:")
            else None
        )

    @asynccontextmanager
    @override
    async def _get_db_connection(self) -> AsyncIterator[Any]:
        async with super()._get_db_connection() as db:
            if not self._fence_schema_ready:
                async with self._fence_schema_lock:
                    if not self._fence_schema_ready:
                        if self._db_path not in ("", ":memory:"):
                            await db.execute("PRAGMA journal_mode = WAL;")
                        await ensure_chat_fence_schema_async(db)
                        await db.commit()
                        self._fence_schema_ready = True

            tx_ctx = _ACTIVE_TX_FENCE.get()
            if tx_ctx is None:
                yield db
                return

            mode, expected_user_id, auth_obj, auto_begin_immediate = tx_ctx
            proxy = _FencedConnectionProxy(
                db, mode=mode, user_id=expected_user_id, auth=auth_obj
            )
            if auto_begin_immediate:
                try:
                    await proxy.execute("BEGIN IMMEDIATE")
                except BaseException:
                    await db.rollback()
                    raise
                try:
                    yield proxy
                except BaseException:
                    await db.rollback()
                    raise
            else:
                yield proxy

    @override
    async def create_session(
        self,
        *,
        app_name: str,
        user_id: str,
        state: dict[str, Any] | None = None,
        session_id: str | None = None,
    ) -> Session:
        permit = _ACTIVE_CHAT_WRITER_PERMIT.get()
        if permit is None or permit.user_id != user_id:
            raise StaleMutationPermitDomainError(
                "Active chat write permit is required to create a session."
            )
        token = _ACTIVE_TX_FENCE.set(("writer", user_id, permit, True))
        try:
            return await super().create_session(
                app_name=app_name,
                user_id=user_id,
                state=state,
                session_id=session_id,
            )
        finally:
            _ACTIVE_TX_FENCE.reset(token)

    @override
    async def append_event(self, session: Session, event: Event) -> Event:
        if event.partial:
            return await super().append_event(session, event)
        permit = _ACTIVE_CHAT_WRITER_PERMIT.get()
        if permit is None or permit.user_id != session.user_id:
            raise StaleMutationPermitDomainError(
                "Active chat write permit is required to append a session event."
            )
        prior_state = dict(session.state)
        token = _ACTIVE_TX_FENCE.set(("writer", session.user_id, permit, False))
        try:
            return await super().append_event(session, event)
        except BaseException:
            session.state = prior_state
            raise
        finally:
            _ACTIVE_TX_FENCE.reset(token)

    @override
    async def delete_session(
        self,
        *,
        app_name: str,
        user_id: str,
        session_id: str,
    ) -> None:
        reset_claim = _ACTIVE_CHAT_RESET_CLAIM.get()
        if reset_claim is not None:
            if reset_claim.user_id != user_id:
                raise StaleResetClaimDomainError(
                    "Reset claim does not match session owner."
                )
            tx_info: tuple[str, str, ChatWritePermit | ResetChatFenceClaim, bool] = (
                "reset",
                user_id,
                reset_claim,
                True,
            )
        else:
            permit = _ACTIVE_CHAT_WRITER_PERMIT.get()
            if permit is None or permit.user_id != user_id:
                raise StaleMutationPermitDomainError(
                    "Active chat write permit or reset claim is required to delete a session."
                )
            tx_info = ("writer", user_id, permit, True)

        token = _ACTIVE_TX_FENCE.set(tx_info)
        try:
            await super().delete_session(
                app_name=app_name,
                user_id=user_id,
                session_id=session_id,
            )
        finally:
            _ACTIVE_TX_FENCE.reset(token)

    async def delete_user_states_for_reset(
        self,
        *,
        app_name: str,
        user_id: str,
    ) -> None:
        """Delete user-scoped ADK state rows atomically under reset claim fencing."""
        reset_claim = _ACTIVE_CHAT_RESET_CLAIM.get()
        if reset_claim is None or reset_claim.user_id != user_id:
            raise StaleResetClaimDomainError(
                "Reset claim is required to clear ADK user_states."
            )
        token = _ACTIVE_TX_FENCE.set(("reset", user_id, reset_claim, True))
        try:
            async with self._get_db_connection() as db:
                await db.execute(
                    "DELETE FROM user_states WHERE app_name = ? AND user_id = ?;",
                    (app_name, user_id),
                )
                await db.commit()
        finally:
            _ACTIVE_TX_FENCE.reset(token)


class PermitGuardedSessionService(BaseSessionService):
    """SessionService wrapper verifying an active mutation permit on every mutating write."""

    def __init__(
        self,
        inner: BaseSessionService,
        permit_verifier: Callable[[], Any],
    ) -> None:
        self._inner = inner
        self._permit_verifier = permit_verifier

    @property
    def inner(self) -> BaseSessionService:
        """Return the underlying ADK session service."""
        return self._inner

    async def _assert_permit(self) -> None:
        import asyncio
        import inspect

        res = self._permit_verifier()
        if inspect.isawaitable(res):
            await res

    @override
    async def create_session(
        self,
        *,
        app_name: str,
        user_id: str,
        state: dict[str, Any] | None = None,
        session_id: str | None = None,
    ) -> Session:
        await self._assert_permit()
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
        return await self._inner.get_session(
            app_name=app_name,
            user_id=user_id,
            session_id=session_id,
            config=config,
        )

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
        await self._assert_permit()
        await self._inner.delete_session(
            app_name=app_name,
            user_id=user_id,
            session_id=session_id,
        )

    @override
    async def append_event(self, session: Session, event: Event) -> Event:
        await self._assert_permit()
        return await self._inner.append_event(session, event)

    async def append_events(
        self, session: Session, events: list[Event]
    ) -> list[Event]:
        await self._assert_permit()
        if hasattr(self._inner, "append_events"):
            return await self._inner.append_events(session, events)
        appended: list[Event] = []
        for ev in events:
            await self._assert_permit()
            appended.append(await self._inner.append_event(session, ev))
        return appended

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


_ACTIVE_CHAT_WRITER_PERMIT: ContextVar[ChatWritePermit | None] = ContextVar(
    "labbuddy_active_chat_writer_permit", default=None
)
_ACTIVE_CHAT_RESET_CLAIM: ContextVar[ResetChatFenceClaim | None] = ContextVar(
    "labbuddy_active_chat_reset_claim", default=None
)
_ACTIVE_TX_FENCE: ContextVar[
    tuple[str, str, ChatWritePermit | ResetChatFenceClaim, bool] | None
] = ContextVar("labbuddy_active_chat_tx_fence", default=None)


@contextmanager
def bind_chat_writer_permit(permit: ChatWritePermit | None) -> Iterator[None]:
    """Bind a ChatWritePermit to the current async execution context."""
    token = _ACTIVE_CHAT_WRITER_PERMIT.set(permit)
    try:
        yield
    finally:
        _ACTIVE_CHAT_WRITER_PERMIT.reset(token)


@contextmanager
def bind_chat_reset_claim(claim: ResetChatFenceClaim | None) -> Iterator[None]:
    """Bind a ResetChatFenceClaim to the current async execution context."""
    token = _ACTIVE_CHAT_RESET_CLAIM.set(claim)
    try:
        yield
    finally:
        _ACTIVE_CHAT_RESET_CLAIM.reset(token)


async def _assert_chat_auth_in_tx(
    db: Any,
    *,
    mode: str,
    user_id: str,
    auth: ChatWritePermit | ResetChatFenceClaim,
) -> None:
    if mode == "writer":
        assert isinstance(auth, ChatWritePermit)
        await assert_chat_writer_fence_in_tx(db, user_id=user_id, permit=auth)
        return
    if mode == "reset":
        assert isinstance(auth, ResetChatFenceClaim)
        await assert_chat_reset_fence_in_tx(db, user_id=user_id, claim=auth)
        return
    raise StaleMutationPermitDomainError(f"Unsupported chat fence mode '{mode}'.")


class _FencedConnectionProxy:
    """Proxy wrapping an aiosqlite connection to validate chat fences inside BEGIN IMMEDIATE."""

    def __init__(
        self,
        conn: Any,
        *,
        mode: str,
        user_id: str,
        auth: ChatWritePermit | ResetChatFenceClaim,
    ) -> None:
        self._conn = conn
        self._mode = mode
        self._user_id = user_id
        self._auth = auth
        self._fence_verified = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    async def verify_fence_in_tx(self) -> None:
        await _assert_chat_auth_in_tx(
            self._conn,
            mode=self._mode,
            user_id=self._user_id,
            auth=self._auth,
        )
        self._fence_verified = True

    def execute(self, sql: str, parameters: Any = None) -> Any:
        normalized = " ".join(sql.strip().rstrip(";").upper().split())
        if normalized == "BEGIN IMMEDIATE":
            async def _begin_and_fence() -> Any:
                res = await (
                    self._conn.execute(sql, parameters)
                    if parameters is not None
                    else self._conn.execute(sql)
                )
                await self.verify_fence_in_tx()
                return res

            return _begin_and_fence()
        if parameters is not None:
            return self._conn.execute(sql, parameters)
        return self._conn.execute(sql)

    async def commit(self) -> None:
        if not self._fence_verified:
            raise StaleMutationPermitDomainError(
                "Chat database write attempted without transaction-scoped fence verification."
            )
        await self.verify_fence_in_tx()
        await self._conn.commit()

    async def rollback(self) -> None:
        await self._conn.rollback()


class FencedSqliteSessionService(SqliteSessionService):
    """Google ADK SqliteSessionService enforcing chat-DB fence checks inside BEGIN IMMEDIATE."""

    def __init__(self, db_path: str) -> None:
        super().__init__(db_path=db_path)
        self._fence_schema_ready = False
        self._fence_schema_lock = asyncio.Lock()
        self.fence_store: ChatFenceStore | None = (
            ChatFenceStore(Path(self._db_path))
            if self._db_path not in ("", ":memory:")
            else None
        )

    @asynccontextmanager
    @override
    async def _get_db_connection(self) -> AsyncIterator[Any]:
        async with super()._get_db_connection() as db:
            if not self._fence_schema_ready:
                async with self._fence_schema_lock:
                    if not self._fence_schema_ready:
                        if self._db_path not in ("", ":memory:"):
                            await db.execute("PRAGMA journal_mode = WAL;")
                        await ensure_chat_fence_schema_async(db)
                        await db.commit()
                        self._fence_schema_ready = True

            tx_ctx = _ACTIVE_TX_FENCE.get()
            if tx_ctx is None:
                yield db
                return

            mode, expected_user_id, auth_obj, auto_begin_immediate = tx_ctx
            proxy = _FencedConnectionProxy(
                db, mode=mode, user_id=expected_user_id, auth=auth_obj
            )
            if auto_begin_immediate:
                try:
                    await proxy.execute("BEGIN IMMEDIATE")
                except BaseException:
                    await db.rollback()
                    raise
                try:
                    yield proxy
                except BaseException:
                    await db.rollback()
                    raise
            else:
                yield proxy

    @override
    async def create_session(
        self,
        *,
        app_name: str,
        user_id: str,
        state: dict[str, Any] | None = None,
        session_id: str | None = None,
    ) -> Session:
        permit = _ACTIVE_CHAT_WRITER_PERMIT.get()
        if permit is None or permit.user_id != user_id:
            raise StaleMutationPermitDomainError(
                "Active chat write permit is required to create a session."
            )
        token = _ACTIVE_TX_FENCE.set(("writer", user_id, permit, True))
        try:
            return await super().create_session(
                app_name=app_name,
                user_id=user_id,
                state=state,
                session_id=session_id,
            )
        finally:
            _ACTIVE_TX_FENCE.reset(token)

    @override
    async def append_event(self, session: Session, event: Event) -> Event:
        if event.partial:
            return await super().append_event(session, event)
        permit = _ACTIVE_CHAT_WRITER_PERMIT.get()
        if permit is None or permit.user_id != session.user_id:
            raise StaleMutationPermitDomainError(
                "Active chat write permit is required to append a session event."
            )
        prior_state = dict(session.state)
        token = _ACTIVE_TX_FENCE.set(("writer", session.user_id, permit, False))
        try:
            return await super().append_event(session, event)
        except BaseException:
            session.state = prior_state
            raise
        finally:
            _ACTIVE_TX_FENCE.reset(token)

    @override
    async def delete_session(
        self,
        *,
        app_name: str,
        user_id: str,
        session_id: str,
    ) -> None:
        reset_claim = _ACTIVE_CHAT_RESET_CLAIM.get()
        if reset_claim is not None:
            if reset_claim.user_id != user_id:
                raise StaleResetClaimDomainError(
                    "Reset claim does not match session owner."
                )
            tx_info: tuple[str, str, ChatWritePermit | ResetChatFenceClaim, bool] = (
                "reset",
                user_id,
                reset_claim,
                True,
            )
        else:
            permit = _ACTIVE_CHAT_WRITER_PERMIT.get()
            if permit is None or permit.user_id != user_id:
                raise StaleMutationPermitDomainError(
                    "Active chat write permit or reset claim is required to delete a session."
                )
            tx_info = ("writer", user_id, permit, True)

        token = _ACTIVE_TX_FENCE.set(tx_info)
        try:
            await super().delete_session(
                app_name=app_name,
                user_id=user_id,
                session_id=session_id,
            )
        finally:
            _ACTIVE_TX_FENCE.reset(token)

    async def delete_user_states_for_reset(
        self,
        *,
        app_name: str,
        user_id: str,
    ) -> None:
        """Delete user-scoped ADK state rows atomically under reset claim fencing."""
        reset_claim = _ACTIVE_CHAT_RESET_CLAIM.get()
        if reset_claim is None or reset_claim.user_id != user_id:
            raise StaleResetClaimDomainError(
                "Reset claim is required to clear ADK user_states."
            )
        token = _ACTIVE_TX_FENCE.set(("reset", user_id, reset_claim, True))
        try:
            async with self._get_db_connection() as db:
                await db.execute(
                    "DELETE FROM user_states WHERE app_name = ? AND user_id = ?;",
                    (app_name, user_id),
                )
                await db.commit()
        finally:
            _ACTIVE_TX_FENCE.reset(token)

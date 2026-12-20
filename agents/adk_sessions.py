"""Fail-closed ADK session sanitization and before-model history enforcement.

Model-generated text events are untrusted by default. Only exact event IDs recorded
in `session.state["trusted_model_event_ids"]` after successful grounding validation,
or explicit safe replacements in `session.state["safe_overrides"]`, may appear in
subsequent LLM requests (both across turns and within the same Runner invocation).
"""

from __future__ import annotations

from collections.abc import Mapping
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
from google.genai import types
from typing_extensions import override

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


def _non_text_parts(content: types.Content) -> list[types.Part]:
    return [
        part for part in (content.parts or []) if getattr(part, "text", None) is None
    ]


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

    model_ev_by_fc_id: dict[str, Event] = {}
    pure_text_events: list[tuple[Event, bool, str]] = []

    for ev in session.events:
        ev_content = ev.content
        if ev_content is None or ev_content.role != "model" or not ev_content.parts:
            continue
        if _has_function_call(ev_content):
            for part in ev_content.parts:
                fc = getattr(part, "function_call", None)
                fc_id = getattr(fc, "id", None) if fc is not None else None
                if fc_id:
                    model_ev_by_fc_id[fc_id] = ev
        elif _has_text_part(ev_content):
            if ev.id in safe_overrides:
                override_text = safe_overrides[ev.id]
                pure_text_events.append(
                    (ev, bool(override_text.strip()), override_text.strip())
                )
            elif ev.id in trusted_ids:
                pure_text_events.append(
                    (ev, True, _extract_joined_text(ev_content))
                )
            else:
                pure_text_events.append((ev, False, ""))

    text_cursor = 0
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
            matched_ev: Event | None = None
            for part in content.parts:
                fc = getattr(part, "function_call", None)
                fc_id = getattr(fc, "id", None) if fc is not None else None
                if fc_id and fc_id in model_ev_by_fc_id:
                    matched_ev = model_ev_by_fc_id[fc_id]
                    break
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
            # Default-deny: remove untrusted text while preserving function_call parts.
            kept_parts = _non_text_parts(content)
            if kept_parts:
                sanitized_contents.append(content.model_copy(update={"parts": kept_parts}))
            continue

        # Pure-text model Content: must match an explicitly trusted or safe-overridden event.
        content_text = _extract_joined_text(content)
        matched_entry: tuple[Event, bool, str] | None = None
        for idx in range(text_cursor, len(pure_text_events)):
            ev, is_allowed, allowed_text = pure_text_events[idx]
            original_text = _extract_joined_text(ev.content)
            if content_text == original_text or (is_allowed and content_text == allowed_text):
                matched_entry = (ev, is_allowed, allowed_text)
                text_cursor = idx + 1
                break

        if matched_entry is None:
            # Unmatched model text: fail closed.
            kept_parts = _non_text_parts(content)
            if kept_parts:
                sanitized_contents.append(content.model_copy(update={"parts": kept_parts}))
            continue

        ev, is_allowed, allowed_text = matched_entry
        if not is_allowed:
            kept_parts = _non_text_parts(content)
            if kept_parts:
                sanitized_contents.append(content.model_copy(update={"parts": kept_parts}))
            continue

        if ev.id in safe_overrides:
            new_parts = _non_text_parts(content)
            new_parts.append(types.Part(text=safe_overrides[ev.id]))
            sanitized_contents.append(content.model_copy(update={"parts": new_parts}))
        else:
            sanitized_contents.append(content)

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

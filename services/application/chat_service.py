"""Application service orchestrating persistent ADK longitudinal chat."""

import asyncio
import datetime
import logging
import sqlite3
from collections.abc import Callable
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.errors._stale_session_error import StaleSessionError
from google.adk.events import Event, EventActions
from google.adk.sessions import BaseSessionService, Session
from google.adk.sessions.base_session_service import GetSessionConfig
from google.adk.sessions.sqlite_session_service import SqliteSessionService

from agents.adk_sessions import (
    SAFE_OVERRIDES_KEY,
    TRUSTED_MODEL_EVENT_IDS_KEY,
    FencedSqliteSessionService,
    PermitGuardedSessionService,
    SanitizedSessionService,
    get_safe_overrides,
    get_trusted_model_event_ids,
)
from agents.chat_fence import ChatFenceStore
from agents.chat_grounding import validate_chat_response
from agents.llm_reliability import classify_llm_error
from agents.longitudinal_chat_agent import (
    CHAT_APP_NAME,
    ChatAgentConfigurationError,
    ValidatedReply,
    aggregate_reply_fragments,
    extract_event_reply_text,
    is_pure_final_model_text_event,
    run_chat_turn,
)
from api.schemas.chat import (
    ChatMessageItem,
    ChatMessageResponseData,
    ChatSessionDetailData,
    ChatSessionSummary,
    ToolProvenanceItem,
)
from app.exceptions import (
    AppError,
    ConflictError,
    ProcessingError,
    ProviderConfigurationError,
    ProviderTimeoutError,
    ResourceNotFoundError,
    ValidationAppError,
    classify_sqlite_error,
)
from config.settings import Settings
from database.repository import ReportRepository
from memory.query_service import LongitudinalQueryService
from services.application.mutation_guard import (
    async_dual_mutation_permit,
    map_permit_domain_error,
)
from services.errors import (
    MutationBlockedByResetDomainError,
    StaleMutationPermitDomainError,
)

CHAT_TURN_TIMEOUT_SECONDS = 45.0
logger = logging.getLogger(__name__)


def _last_user_text_index(events: list[Event]) -> int:
    """Return index of the latest user text message event, or -1 if absent."""
    for idx in range(len(events) - 1, -1, -1):
        ev = events[idx]
        if (
            ev.content
            and ev.content.role == "user"
            and ev.content.parts
            and any(
                getattr(p, "text", None) and p.text.strip() for p in ev.content.parts
            )
        ):
            return idx
    return -1


def _verify_validated_reply_provenance(
    validated_reply: ValidatedReply | None,
    raw_reply: str,
    turn_events: list[Event],
    existing_overrides: dict[str, str],
) -> list[str]:
    """Verify exact 1:1 text provenance between raw_reply and persisted ADK events.

    Returns the exact list of verified event IDs to approve, or an empty list
    (fail-closed) whenever correspondence is incomplete, mismatched, or ambiguous.
    """
    if (
        validated_reply is None
        or not validated_reply.provenance_complete
        or not validated_reply.fragments
    ):
        return []

    if validated_reply.text != raw_reply:
        return []

    reconstructed = aggregate_reply_fragments(validated_reply.fragments)
    if reconstructed != raw_reply:
        return []

    events_by_id: dict[str, list[Event]] = {}
    for ev in turn_events:
        if ev.id:
            events_by_id.setdefault(ev.id, []).append(ev)

    seen_fragment_ids: set[str] = set()
    verified_ids: list[str] = []
    for fragment in validated_reply.fragments:
        if not fragment.event_id or fragment.event_id in seen_fragment_ids:
            return []
        seen_fragment_ids.add(fragment.event_id)

        if fragment.event_id in existing_overrides:
            return []

        matches = events_by_id.get(fragment.event_id, [])
        if len(matches) != 1:
            return []

        ev = matches[0]
        if not is_pure_final_model_text_event(ev):
            return []

        if extract_event_reply_text(ev) != fragment.text:
            return []

        verified_ids.append(ev.id)

    return verified_ids


def _extract_messages(session: Session) -> list[ChatMessageItem]:
    """Extract user and approved/safe-overridden assistant messages from ADK events."""
    overrides = get_safe_overrides(session.state)
    trusted_ids = get_trusted_model_event_ids(session.state)
    items: list[ChatMessageItem] = []
    for ev in session.events:
        if not ev.content or not ev.content.parts:
            continue
        role = ev.content.role
        if role not in {"user", "model"}:
            continue
        texts = [
            p.text.strip()
            for p in ev.content.parts
            if getattr(p, "text", None) and p.text.strip()
        ]
        if not texts:
            continue
        if role == "model":
            if ev.id in overrides:
                content = str(overrides[ev.id]).strip()
                if not content:
                    continue
            elif ev.id in trusted_ids:
                content = "\n".join(texts)
            else:
                # Fail-closed: never surface unapproved model text.
                continue
        else:
            content = "\n".join(texts)
        ts = datetime.datetime.fromtimestamp(
            ev.timestamp or session.last_update_time, tz=datetime.timezone.utc
        )
        items.append(
            ChatMessageItem(
                role="assistant" if role == "model" else "user",
                content=content,
                timestamp=ts,
            )
        )
    return items


class LongitudinalChatService:
    """User-scoped application service for multi-turn longitudinal lab chat."""

    def __init__(
        self,
        *,
        repository: ReportRepository,
        session_service: BaseSessionService,
        ai_settings: Settings,
        agent_builder: Callable[..., LlmAgent] | None = None,
        timeout_seconds: float | None = None,
        permit_ttl_seconds: float = 60.0,
        heartbeat_interval_seconds: float | None = None,
    ) -> None:
        self.repository = repository
        self.query_service = LongitudinalQueryService(repository)
        raw_ss: BaseSessionService = session_service
        while isinstance(raw_ss, (SanitizedSessionService, PermitGuardedSessionService)):
            raw_ss = raw_ss.inner
        if (
            isinstance(raw_ss, SqliteSessionService)
            and not isinstance(raw_ss, FencedSqliteSessionService)
            and getattr(raw_ss, "_db_path", "") not in ("", ":memory:")
        ):
            raw_ss = FencedSqliteSessionService(db_path=str(raw_ss._db_path))

        self._raw_session_service: BaseSessionService = raw_ss
        self.session_service: BaseSessionService = (
            session_service
            if isinstance(session_service, SanitizedSessionService)
            and session_service.inner is raw_ss
            else SanitizedSessionService(raw_ss)
        )
        self.chat_fence_store: ChatFenceStore | None = (
            raw_ss.fence_store
            if isinstance(raw_ss, FencedSqliteSessionService)
            else None
        )
        self.ai_settings = ai_settings
        self.agent_builder = agent_builder
        self.timeout_seconds = (
            timeout_seconds
            if timeout_seconds is not None
            else ai_settings.chat_turn_timeout_seconds
        )
        self.permit_ttl_seconds = permit_ttl_seconds
        self.heartbeat_interval_seconds = heartbeat_interval_seconds

    async def create_session(self, user_id: str) -> ChatSessionSummary:
        """Create a new persistent ADK conversation session bound to user_id."""
        async with async_dual_mutation_permit(
            self.repository,
            self.chat_fence_store,
            user_id,
            "chat_create_session",
            ttl_seconds=self.permit_ttl_seconds,
            heartbeat_interval_seconds=self.heartbeat_interval_seconds,
        ) as (permit, _chat_permit):
            guarded = PermitGuardedSessionService(
                self.session_service,
                lambda: asyncio.to_thread(
                    self.repository.verify_mutation_permit_active, permit
                ),
            )
            try:
                session = await guarded.create_session(
                    app_name=CHAT_APP_NAME,
                    user_id=user_id,
                )
            except (
                MutationBlockedByResetDomainError,
                StaleMutationPermitDomainError,
            ) as exc:
                mapped = map_permit_domain_error(exc)
                assert mapped is not None
                raise mapped from exc
            return ChatSessionSummary(
                session_id=session.id,
                updated_at=datetime.datetime.fromtimestamp(
                    session.last_update_time, tz=datetime.timezone.utc
                ),
                message_count=0,
                preview="",
            )

    async def list_sessions(self, user_id: str) -> list[ChatSessionSummary]:
        """List all conversation sessions owned by user_id."""
        resp = await self.session_service.list_sessions(
            app_name=CHAT_APP_NAME,
            user_id=user_id,
        )
        summaries: list[ChatSessionSummary] = []
        for s in resp.sessions:
            full = await self.session_service.get_session(
                app_name=CHAT_APP_NAME,
                user_id=user_id,
                session_id=s.id,
            )
            msgs = _extract_messages(full) if full is not None else []
            preview = msgs[0].content[:80] if msgs else "New conversation"
            summaries.append(
                ChatSessionSummary(
                    session_id=s.id,
                    updated_at=datetime.datetime.fromtimestamp(
                        s.last_update_time, tz=datetime.timezone.utc
                    ),
                    message_count=len(msgs),
                    preview=preview,
                )
            )
        return summaries

    async def get_session_history(
        self,
        user_id: str,
        session_id: str,
        num_recent_events: int | None = None,
    ) -> ChatSessionDetailData:
        """Return conversation history for an owned session, or raise 404."""
        if num_recent_events is not None and num_recent_events < 0:
            raise ValidationAppError("num_recent_events cannot be negative.")
        config = (
            GetSessionConfig(num_recent_events=num_recent_events)
            if num_recent_events is not None
            else None
        )
        session = await self.session_service.get_session(
            app_name=CHAT_APP_NAME,
            user_id=user_id,
            session_id=session_id,
            config=config,
        )
        if session is None:
            raise ResourceNotFoundError(f"Chat session '{session_id}' not found.")
        return ChatSessionDetailData(
            session_id=session.id,
            messages=_extract_messages(session),
        )

    async def delete_session(self, user_id: str, session_id: str) -> None:
        """Delete an owned conversation session without touching laboratory data."""
        async with async_dual_mutation_permit(
            self.repository,
            self.chat_fence_store,
            user_id,
            "chat_delete_session",
            ttl_seconds=self.permit_ttl_seconds,
            heartbeat_interval_seconds=self.heartbeat_interval_seconds,
        ) as (permit, _chat_permit):
            session = await self.session_service.get_session(
                app_name=CHAT_APP_NAME,
                user_id=user_id,
                session_id=session_id,
            )
            if session is None:
                raise ResourceNotFoundError(f"Chat session '{session_id}' not found.")
            guarded = PermitGuardedSessionService(
                self.session_service,
                lambda: asyncio.to_thread(
                    self.repository.verify_mutation_permit_active, permit
                ),
            )
            try:
                await guarded.delete_session(
                    app_name=CHAT_APP_NAME,
                    user_id=user_id,
                    session_id=session_id,
                )
            except (
                MutationBlockedByResetDomainError,
                StaleMutationPermitDomainError,
            ) as exc:
                mapped = map_permit_domain_error(exc)
                assert mapped is not None
                raise mapped from exc

    async def send_message(
        self, user_id: str, session_id: str, message: str
    ) -> ChatMessageResponseData:
        """Send a user message, execute the ADK agent, validate grounding, and return."""
        cleaned = message.strip()
        if not cleaned:
            raise ValidationAppError("Message cannot be empty.")

        async with async_dual_mutation_permit(
            self.repository,
            self.chat_fence_store,
            user_id,
            "chat_send_message",
            ttl_seconds=self.permit_ttl_seconds,
            heartbeat_interval_seconds=self.heartbeat_interval_seconds,
        ) as (permit, _chat_permit):
            session = await self.session_service.get_session(
                app_name=CHAT_APP_NAME,
                user_id=user_id,
                session_id=session_id,
            )
            if session is None:
                raise ResourceNotFoundError(f"Chat session '{session_id}' not found.")

            guarded_session_service = PermitGuardedSessionService(
                self.session_service,
                lambda: asyncio.to_thread(
                    self.repository.verify_mutation_permit_active, permit
                ),
            )
            validated_reply_sink: list[ValidatedReply] = []
            try:
                raw_reply, tool_trace = await asyncio.wait_for(
                    run_chat_turn(
                        repository=self.repository,
                        query_service=self.query_service,
                        session_service=guarded_session_service,
                        user_id=user_id,
                        session_id=session_id,
                        user_message=cleaned,
                        settings=self.ai_settings,
                        agent_builder=self.agent_builder,
                        validated_reply_sink=validated_reply_sink,
                    ),
                    timeout=self.timeout_seconds,
                )
            except (
                MutationBlockedByResetDomainError,
                StaleMutationPermitDomainError,
            ) as exc:
                mapped = map_permit_domain_error(exc)
                assert mapped is not None
                raise mapped from exc
            except ChatAgentConfigurationError as exc:
                raise ProviderConfigurationError(
                    "Conversational assistant is not configured right now."
                ) from exc
            except StaleSessionError as exc:
                raise ConflictError(
                    "Conversation was updated by another request; please retry your message."
                ) from exc
            except asyncio.TimeoutError as exc:
                raise ProviderTimeoutError(
                    "Conversational request timed out. Your prior messages remain saved."
                ) from exc
            except sqlite3.Error as exc:
                classified_db = classify_sqlite_error(exc)
                if classified_db is not None:
                    logger.warning(
                        "Conversational turn storage error for session=%s: category=%s",
                        session_id,
                        classified_db.error_code,
                    )
                    raise classified_db from exc
                raise
            except AppError:
                raise
            except Exception as exc:
                classified_llm = classify_llm_error(exc)
                if classified_llm is not None:
                    logger.warning(
                        "Conversational provider error for session=%s: category=%s error=%s",
                        session_id,
                        classified_llm.error_code,
                        type(exc).__name__,
                    )
                    raise classified_llm from exc
                logger.warning(
                    "Conversational turn failed for session=%s: %s",
                    session_id,
                    type(exc).__name__,
                )
                raise ProcessingError(
                    "Unable to process your question right now. Your prior messages remain saved."
                ) from exc

            if not raw_reply:
                raise ProcessingError(
                    "The assistant returned an empty response. Your prior messages remain saved.",
                    error_code="EMPTY_MODEL_RESPONSE",
                )

            try:
                await asyncio.to_thread(
                    self.repository.heartbeat_mutation_permit,
                    permit,
                    ttl_seconds=self.permit_ttl_seconds,
                )
            except (
                MutationBlockedByResetDomainError,
                StaleMutationPermitDomainError,
            ) as exc:
                mapped = map_permit_domain_error(exc)
                assert mapped is not None
                raise mapped from exc

            registry_entries = self.repository.get_active_catalog_entries(
                active_only=False
            )
            grounding = validate_chat_response(
                raw_reply,
                tool_trace,
                user_message=cleaned,
                registry_entries=registry_entries,
            )

            # Persist explicit trust/override decisions using raw session state while
            # keeping all unapproved model text fail-closed in sanitized history.
            refreshed = await self._raw_session_service.get_session(
                app_name=CHAT_APP_NAME,
                user_id=user_id,
                session_id=session_id,
            )
            if refreshed is None or not refreshed.events:
                raise ProcessingError(
                    "Unable to verify conversation state safely. Please retry your message."
                )

            last_user_idx = _last_user_text_index(refreshed.events)
            turn_events = refreshed.events[last_user_idx + 1 :]
            turn_model_text_events = [
                ev
                for ev in turn_events
                if ev.content
                and ev.content.role == "model"
                and ev.content.parts
                and any(
                    getattr(p, "text", None) and p.text.strip()
                    for p in ev.content.parts
                )
            ]

            if grounding.status == "VALID":
                existing_trusted = get_trusted_model_event_ids(refreshed.state)
                existing_overrides = get_safe_overrides(refreshed.state)
                validated_reply = (
                    validated_reply_sink[0] if len(validated_reply_sink) == 1 else None
                )
                approved_in_turn = _verify_validated_reply_provenance(
                    validated_reply,
                    raw_reply,
                    turn_events,
                    existing_overrides,
                )
                if not approved_in_turn:
                    raise ProcessingError(
                        "Unable to verify approved assistant response. Please retry your message."
                    )
                new_trusted = sorted(
                    (existing_trusted | set(approved_in_turn))
                    - set(existing_overrides.keys())
                )
                state_delta: dict[str, Any] = {TRUSTED_MODEL_EVENT_IDS_KEY: new_trusted}
                try:
                    await guarded_session_service.append_event(
                        refreshed,
                        Event(
                            author="system",
                            actions=EventActions(state_delta=state_delta),
                        ),
                    )
                except (
                    MutationBlockedByResetDomainError,
                    StaleMutationPermitDomainError,
                ) as exc:
                    mapped = map_permit_domain_error(exc)
                    assert mapped is not None
                    raise mapped from exc
                except StaleSessionError as exc:
                    raise ConflictError(
                        "Conversation was updated by another request; please retry your message."
                    ) from exc
                except sqlite3.Error as exc:
                    classified_db = classify_sqlite_error(exc)
                    if classified_db is not None:
                        logger.warning(
                            "Failed to persist trusted event IDs for session=%s: category=%s",
                            session_id,
                            classified_db.error_code,
                        )
                        raise classified_db from exc
                    raise
                except Exception as exc:
                    logger.warning(
                        "Failed to persist trusted event IDs for session=%s: %s",
                        session_id,
                        type(exc).__name__,
                    )
                    raise ProcessingError(
                        "Unable to save verified conversation state. Please retry your message."
                    ) from exc
            else:
                if turn_model_text_events:
                    overrides = dict(get_safe_overrides(refreshed.state))
                    pure_text_turn_events = [
                        ev
                        for ev in turn_model_text_events
                        if not ev.get_function_calls()
                        and not ev.get_function_responses()
                    ]
                    target_override_ev = (
                        pure_text_turn_events[-1]
                        if pure_text_turn_events
                        else turn_model_text_events[-1]
                    )
                    for ev in turn_model_text_events:
                        overrides[ev.id] = (
                            grounding.safe_response
                            if ev.id == target_override_ev.id
                            else ""
                        )
                    turn_ids = {ev.id for ev in turn_model_text_events}
                    remaining_trusted = sorted(
                        get_trusted_model_event_ids(refreshed.state) - turn_ids
                    )
                    state_delta = {
                        SAFE_OVERRIDES_KEY: overrides,
                        TRUSTED_MODEL_EVENT_IDS_KEY: remaining_trusted,
                    }
                    try:
                        await guarded_session_service.append_event(
                            refreshed,
                            Event(
                                author="system",
                                actions=EventActions(state_delta=state_delta),
                            ),
                        )
                    except (
                        MutationBlockedByResetDomainError,
                        StaleMutationPermitDomainError,
                    ) as exc:
                        mapped = map_permit_domain_error(exc)
                        assert mapped is not None
                        raise mapped from exc
                    except StaleSessionError as exc:
                        raise ConflictError(
                            "Conversation was updated by another request; please retry your message."
                        ) from exc
                    except sqlite3.Error as exc:
                        classified_db = classify_sqlite_error(exc)
                        if classified_db is not None:
                            logger.warning(
                                "Failed to persist safe override for session=%s: category=%s",
                                session_id,
                                classified_db.error_code,
                            )
                            raise classified_db from exc
                        raise
                    except Exception as exc:
                        logger.warning(
                            "Failed to persist safe override for session=%s: %s",
                            session_id,
                            type(exc).__name__,
                        )
                        raise ProcessingError(
                            "Unable to save safe response override. The unverified response remains excluded."
                        ) from exc

            limitations: list[str] = []
            for entry in tool_trace:
                out = entry.get("output")
                if isinstance(out, dict):
                    for lim in out.get("limitations", []):
                        if isinstance(lim, str) and lim not in limitations:
                            limitations.append(lim)

            provenance = [
                ToolProvenanceItem(
                    tool_name=str(entry["tool_name"]),
                    arguments=dict(entry.get("arguments", {})),
                )
                for entry in tool_trace
            ]

            return ChatMessageResponseData(
                session_id=session_id,
                reply=grounding.safe_response,
                grounding_status=grounding.status,
                grounding_warnings=grounding.warnings,
                tool_provenance=provenance,
                limitations=limitations,
                timestamp=datetime.datetime.now(datetime.timezone.utc),
            )

"""Application service orchestrating persistent ADK longitudinal chat."""

import asyncio
import datetime
import logging
from collections.abc import Callable
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.errors._stale_session_error import StaleSessionError
from google.adk.events import Event, EventActions
from google.adk.sessions import BaseSessionService, Session
from google.adk.sessions.base_session_service import GetSessionConfig

from agents.adk_sessions import SanitizedSessionService
from agents.chat_grounding import validate_chat_response
from agents.longitudinal_chat_agent import (
    CHAT_APP_NAME,
    ChatAgentConfigurationError,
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
    ConflictError,
    ProcessingError,
    ResourceNotFoundError,
    ValidationAppError,
)
from config.settings import Settings
from database.repository import ReportRepository
from memory.query_service import LongitudinalQueryService

CHAT_TURN_TIMEOUT_SECONDS = 45.0
logger = logging.getLogger(__name__)


def _extract_messages(session: Session) -> list[ChatMessageItem]:
    """Extract user and final assistant text messages from ADK session events."""
    overrides = session.state.get("safe_overrides", {})
    if not isinstance(overrides, dict):
        overrides = {}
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
        content = "\n".join(texts)
        if role == "model" and ev.id in overrides:
            content = str(overrides[ev.id])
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
    ) -> None:
        self.repository = repository
        self.query_service = LongitudinalQueryService(repository)
        self.session_service: BaseSessionService = (
            session_service
            if isinstance(session_service, SanitizedSessionService)
            else SanitizedSessionService(session_service)
        )
        self.ai_settings = ai_settings
        self.agent_builder = agent_builder
        self.timeout_seconds = (
            timeout_seconds
            if timeout_seconds is not None
            else ai_settings.chat_turn_timeout_seconds
        )

    async def create_session(self, user_id: str) -> ChatSessionSummary:
        """Create a new persistent ADK conversation session bound to user_id."""
        session = await self.session_service.create_session(
            app_name=CHAT_APP_NAME,
            user_id=user_id,
        )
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
        session = await self.session_service.get_session(
            app_name=CHAT_APP_NAME,
            user_id=user_id,
            session_id=session_id,
        )
        if session is None:
            raise ResourceNotFoundError(f"Chat session '{session_id}' not found.")
        await self.session_service.delete_session(
            app_name=CHAT_APP_NAME,
            user_id=user_id,
            session_id=session_id,
        )

    async def send_message(
        self, user_id: str, session_id: str, message: str
    ) -> ChatMessageResponseData:
        """Send a user message, execute the ADK agent, validate grounding, and return."""
        cleaned = message.strip()
        if not cleaned:
            raise ValidationAppError("Message cannot be empty.")

        session = await self.session_service.get_session(
            app_name=CHAT_APP_NAME,
            user_id=user_id,
            session_id=session_id,
        )
        if session is None:
            raise ResourceNotFoundError(f"Chat session '{session_id}' not found.")

        try:
            raw_reply, tool_trace = await asyncio.wait_for(
                run_chat_turn(
                    repository=self.repository,
                    query_service=self.query_service,
                    session_service=self.session_service,
                    user_id=user_id,
                    session_id=session_id,
                    user_message=cleaned,
                    settings=self.ai_settings,
                    agent_builder=self.agent_builder,
                ),
                timeout=self.timeout_seconds,
            )
        except ChatAgentConfigurationError as exc:
            raise ProcessingError(
                "Conversational assistant is not configured (missing model API key)."
            ) from exc
        except StaleSessionError as exc:
            raise ConflictError(
                "Conversation was updated by another request; please retry your message."
            ) from exc
        except asyncio.TimeoutError as exc:
            raise ProcessingError(
                "Conversational request timed out. Your prior messages remain saved."
            ) from exc
        except Exception as exc:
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
                "The assistant returned an empty response. Your prior messages remain saved."
            )

        registry_entries = self.repository.get_active_catalog_entries(active_only=False)
        grounding = validate_chat_response(
            raw_reply,
            tool_trace,
            user_message=cleaned,
            registry_entries=registry_entries,
        )

        if grounding.status == "WARNING":
            refreshed = await self.session_service.get_session(
                app_name=CHAT_APP_NAME,
                user_id=user_id,
                session_id=session_id,
            )
            if refreshed is not None and refreshed.events:
                last_user_idx = -1
                for idx in range(len(refreshed.events) - 1, -1, -1):
                    ev = refreshed.events[idx]
                    if (
                        ev.content
                        and ev.content.role == "user"
                        and ev.content.parts
                        and any(
                            getattr(p, "text", None) and p.text.strip()
                            for p in ev.content.parts
                        )
                    ):
                        last_user_idx = idx
                        break

                turn_events = refreshed.events[last_user_idx + 1 :]
                model_text_events = [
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
                if model_text_events:
                    overrides = dict(refreshed.state.get("safe_overrides", {}))
                    for earlier_ev in model_text_events[:-1]:
                        overrides[earlier_ev.id] = ""
                    overrides[model_text_events[-1].id] = grounding.safe_response
                    try:
                        await self.session_service.append_event(
                            refreshed,
                            Event(
                                author="system",
                                actions=EventActions(
                                    state_delta={"safe_overrides": overrides}
                                ),
                            ),
                        )
                    except StaleSessionError as exc:
                        raise ConflictError(
                            "Conversation was updated by another request; please retry your message."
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

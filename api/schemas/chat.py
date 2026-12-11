"""Pydantic request and response schemas for conversational longitudinal chat."""

import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ChatSessionSummary(BaseModel):
    """Metadata summary for one persistent conversation session."""

    model_config = ConfigDict(extra="forbid")

    session_id: str
    updated_at: datetime.datetime
    message_count: int = 0
    preview: str = ""


class ChatMessageItem(BaseModel):
    """Single conversational turn extracted from persisted ADK events."""

    model_config = ConfigDict(extra="forbid")

    role: str
    content: str
    timestamp: datetime.datetime


class ChatSessionDetailData(BaseModel):
    """Full conversation history for an owned session."""

    model_config = ConfigDict(extra="forbid")

    session_id: str
    messages: list[ChatMessageItem] = Field(default_factory=list)


class SendChatMessageRequest(BaseModel):
    """Request body for sending a user message to a chat session."""

    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=2000)


class ToolProvenanceItem(BaseModel):
    """Summary of one deterministic tool invocation executed during a turn."""

    model_config = ConfigDict(extra="forbid")

    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ChatMessageResponseData(BaseModel):
    """Grounded assistant response with tool provenance and limitations."""

    model_config = ConfigDict(extra="forbid")

    session_id: str
    reply: str
    grounding_status: str
    grounding_warnings: list[str] = Field(default_factory=list)
    tool_provenance: list[ToolProvenanceItem] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    timestamp: datetime.datetime

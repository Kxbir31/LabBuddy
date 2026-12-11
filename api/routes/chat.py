"""Authenticated conversational longitudinal chat routes."""

from fastapi import APIRouter, Depends, status

from api.schemas.chat import (
    ChatMessageResponseData,
    ChatSessionDetailData,
    ChatSessionSummary,
    SendChatMessageRequest,
)
from api.schemas.common import ApiResponse
from app.dependencies import get_chat_service, get_current_user
from database.models import StoredUser
from services.application.chat_service import LongitudinalChatService

router = APIRouter(prefix="/api/v1/chat", tags=["chat"])


@router.post(
    "/sessions",
    response_model=ApiResponse[ChatSessionSummary],
    status_code=status.HTTP_201_CREATED,
)
async def create_chat_session(
    current_user: StoredUser = Depends(get_current_user),
    chat_service: LongitudinalChatService = Depends(get_chat_service),
) -> ApiResponse[ChatSessionSummary]:
    """Create a new persistent conversation session for the authenticated user."""
    data = await chat_service.create_session(current_user.id)
    return ApiResponse[ChatSessionSummary](success=True, data=data)


@router.get("/sessions", response_model=ApiResponse[list[ChatSessionSummary]])
async def list_chat_sessions(
    current_user: StoredUser = Depends(get_current_user),
    chat_service: LongitudinalChatService = Depends(get_chat_service),
) -> ApiResponse[list[ChatSessionSummary]]:
    """List conversation sessions owned by the authenticated user."""
    data = await chat_service.list_sessions(current_user.id)
    return ApiResponse[list[ChatSessionSummary]](success=True, data=data)


@router.get(
    "/sessions/{session_id}",
    response_model=ApiResponse[ChatSessionDetailData],
)
async def get_chat_session(
    session_id: str,
    current_user: StoredUser = Depends(get_current_user),
    chat_service: LongitudinalChatService = Depends(get_chat_service),
) -> ApiResponse[ChatSessionDetailData]:
    """Retrieve message history for an owned conversation session."""
    data = await chat_service.get_session_history(current_user.id, session_id)
    return ApiResponse[ChatSessionDetailData](success=True, data=data)


@router.post(
    "/sessions/{session_id}/messages",
    response_model=ApiResponse[ChatMessageResponseData],
)
async def send_chat_message(
    session_id: str,
    payload: SendChatMessageRequest,
    current_user: StoredUser = Depends(get_current_user),
    chat_service: LongitudinalChatService = Depends(get_chat_service),
) -> ApiResponse[ChatMessageResponseData]:
    """Send a natural-language question to the longitudinal assistant."""
    data = await chat_service.send_message(
        user_id=current_user.id,
        session_id=session_id,
        message=payload.message,
    )
    return ApiResponse[ChatMessageResponseData](success=True, data=data)


@router.delete(
    "/sessions/{session_id}",
    response_model=ApiResponse[dict[str, bool]],
)
async def delete_chat_session(
    session_id: str,
    current_user: StoredUser = Depends(get_current_user),
    chat_service: LongitudinalChatService = Depends(get_chat_service),
) -> ApiResponse[dict[str, bool]]:
    """Delete an owned conversation session without affecting laboratory data."""
    await chat_service.delete_session(current_user.id, session_id)
    return ApiResponse[dict[str, bool]](success=True, data={"deleted": True})

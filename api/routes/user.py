"""Authenticated user workspace management routes (data reset)."""

from fastapi import APIRouter, Depends

from api.schemas.auth import UserDataResetData, UserDataResetRequest
from api.schemas.common import ApiResponse
from app.dependencies import get_auth_service, get_current_token, get_current_user
from database.models import StoredUser
from services.application.auth_service import AuthService

router = APIRouter(prefix="/api/v1/user", tags=["user"])


@router.delete("/data", response_model=ApiResponse[UserDataResetData])
async def reset_user_data(
    payload: UserDataResetRequest,
    current_user: StoredUser = Depends(get_current_user),
    current_token: str = Depends(get_current_token),
    auth_service: AuthService = Depends(get_auth_service),
) -> ApiResponse[UserDataResetData]:
    """Permanently delete all chat sessions, reports, results, memory, and explanations for the caller."""
    await auth_service.reset_user_data(
        user_id=current_user.id,
        current_token=current_token,
        confirm=payload.confirm,
        confirmation_phrase=payload.confirmation_phrase,
    )
    return ApiResponse[UserDataResetData](
        success=True,
        data=UserDataResetData(
            reset_completed=True,
            account_retained=True,
            other_sessions_revoked=True,
        ),
        message="All LabBuddy workspace data has been permanently deleted.",
    )

"""Authenticated user workspace management routes (data reset & reset-operation status)."""

from fastapi import APIRouter, Depends

from api.schemas.auth import (
    ResetOperationStatusData,
    UserDataResetData,
    UserDataResetRequest,
)
from api.schemas.common import ApiResponse
from app.dependencies import (
    get_auth_service,
    get_current_token,
    get_current_user,
    get_reset_journal_service,
)
from database.models import ResetOperationRecord, StoredUser
from services.application.auth_service import AuthService
from services.application.reset_journal_service import ResetJournalService

router = APIRouter(prefix="/api/v1/user", tags=["user"])


def _to_status_data(record: ResetOperationRecord) -> ResetOperationStatusData:
    return ResetOperationStatusData(
        operation_id=record.operation_id,
        status=record.status.value,
        phase=record.phase.value,
        attempt_count=record.attempt_count,
        last_failure_code=record.last_failure_code,
        created_at=record.created_at,
        updated_at=record.updated_at,
        completed_at=record.completed_at,
    )


@router.get(
    "/data/reset-operations/active",
    response_model=ApiResponse[ResetOperationStatusData | None],
)
def get_active_reset_operation_status(
    current_user: StoredUser = Depends(get_current_user),
    reset_journal: ResetJournalService = Depends(get_reset_journal_service),
) -> ApiResponse[ResetOperationStatusData | None]:
    """Return the caller's active reset-operation record, if one exists."""
    record = reset_journal.get_active_operation(user_id=current_user.id)
    return ApiResponse[ResetOperationStatusData | None](
        success=True,
        data=_to_status_data(record) if record is not None else None,
    )


@router.get(
    "/data/reset-operations/{operation_id}",
    response_model=ApiResponse[ResetOperationStatusData],
)
def get_reset_operation_status(
    operation_id: str,
    current_user: StoredUser = Depends(get_current_user),
    reset_journal: ResetJournalService = Depends(get_reset_journal_service),
) -> ApiResponse[ResetOperationStatusData]:
    """Return the status of a single reset operation owned by the authenticated caller."""
    record = reset_journal.get_operation(
        user_id=current_user.id, operation_id=operation_id
    )
    return ApiResponse[ResetOperationStatusData](
        success=True,
        data=_to_status_data(record),
    )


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

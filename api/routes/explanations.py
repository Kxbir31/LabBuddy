"""AI explanation generation and explanation history routes."""

from fastapi import APIRouter, Depends, Query

from api.schemas.common import ApiResponse
from api.schemas.explanations import (
    ExplanationHistoryData,
    ExplanationListData,
    ExplanationNoteView,
    GenerateExplanationsData,
    GenerateExplanationsRequest,
)
from app.dependencies import get_current_user, get_explanation_app_service
from database.models import StoredUser
from services.application.explanation_app_service import ExplanationAppService

router = APIRouter(prefix="/api/v1/explanations", tags=["explanations"])


@router.post("/generate", response_model=ApiResponse[GenerateExplanationsData])
def generate_explanations(
    payload: GenerateExplanationsRequest,
    current_user: StoredUser = Depends(get_current_user),
    service: ExplanationAppService = Depends(get_explanation_app_service),
) -> ApiResponse[GenerateExplanationsData]:
    """Generate, validate, and persist explanations for selected or all verified tests."""
    data = service.generate_explanations(
        user_id=current_user.id,
        test_ids=payload.test_ids,
    )
    return ApiResponse[GenerateExplanationsData](
        success=True,
        data=data,
        message="Explanations generated successfully.",
    )


@router.get("", response_model=ApiResponse[ExplanationListData])
def list_explanations(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    test_id: str | None = Query(default=None),
    source: str | None = Query(default=None),
    current_user: StoredUser = Depends(get_current_user),
    service: ExplanationAppService = Depends(get_explanation_app_service),
) -> ApiResponse[ExplanationListData]:
    """List stored explanations owned by the authenticated user."""
    data = service.list_explanations(
        user_id=current_user.id,
        page=page,
        page_size=page_size,
        test_id=test_id,
        source=source,
    )
    return ApiResponse[ExplanationListData](success=True, data=data)


@router.get("/test/{test_id}", response_model=ApiResponse[ExplanationHistoryData])
def get_test_explanation_history(
    test_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    source: str | None = Query(default=None),
    current_user: StoredUser = Depends(get_current_user),
    service: ExplanationAppService = Depends(get_explanation_app_service),
) -> ApiResponse[ExplanationHistoryData]:
    """Return historical explanations for a single test without overwriting prior versions."""
    data = service.get_test_explanation_history(
        user_id=current_user.id,
        test_id=test_id,
        page=page,
        page_size=page_size,
        source=source,
    )
    return ApiResponse[ExplanationHistoryData](success=True, data=data)


@router.get("/{explanation_id}", response_model=ApiResponse[ExplanationNoteView])
def get_explanation(
    explanation_id: int,
    current_user: StoredUser = Depends(get_current_user),
    service: ExplanationAppService = Depends(get_explanation_app_service),
) -> ApiResponse[ExplanationNoteView]:
    """Return a single stored explanation owned by the authenticated user."""
    data = service.get_explanation(
        user_id=current_user.id,
        explanation_id=explanation_id,
    )
    return ApiResponse[ExplanationNoteView](success=True, data=data)

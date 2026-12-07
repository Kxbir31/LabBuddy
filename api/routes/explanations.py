"""AI explanation generation and explanation history routes."""

from fastapi import APIRouter, Depends, Query

from api.schemas.common import ApiResponse
from api.schemas.explanations import (
    ExplanationHistoryData,
    ExplanationListData,
    ExplanationNoteView,
    GenerateExplanationsData,
    GenerateExplanationsRequest,
    ReportAnalysisDetailData,
    ReportExplanationListItem,
    ReportExplanationView,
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


@router.get("/reports", response_model=ApiResponse[list[ReportExplanationListItem]])
def list_report_explanations(
    current_user: StoredUser = Depends(get_current_user),
    service: ExplanationAppService = Depends(get_explanation_app_service),
) -> ApiResponse[list[ReportExplanationListItem]]:
    """List all owned reports with report-level explanation availability and counts."""
    data = service.list_report_summaries(current_user.id)
    return ApiResponse[list[ReportExplanationListItem]](success=True, data=data)


@router.get(
    "/reports/{report_id}", response_model=ApiResponse[ReportAnalysisDetailData]
)
def get_report_analysis(
    report_id: int,
    current_user: StoredUser = Depends(get_current_user),
    service: ExplanationAppService = Depends(get_explanation_app_service),
) -> ApiResponse[ReportAnalysisDetailData]:
    """Return complete report-level findings, latest explanation, and explanation history."""
    data = service.get_report_analysis(user_id=current_user.id, report_id=report_id)
    return ApiResponse[ReportAnalysisDetailData](success=True, data=data)


@router.post(
    "/reports/{report_id}/generate",
    response_model=ApiResponse[ReportExplanationView],
)
def generate_report_explanation(
    report_id: int,
    current_user: StoredUser = Depends(get_current_user),
    service: ExplanationAppService = Depends(get_explanation_app_service),
) -> ApiResponse[ReportExplanationView]:
    """Generate, validate, and persist a comprehensive report-level explanation."""
    data = service.generate_report_explanation(
        user_id=current_user.id,
        report_id=report_id,
    )
    return ApiResponse[ReportExplanationView](
        success=True,
        data=data,
        message="Report analysis generated successfully.",
    )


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

"""Report management and laboratory result viewer routes."""

import datetime

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status

from api.schemas.common import ApiResponse
from api.schemas.explanations import ReportExplanationView
from api.schemas.reports import (
    ConfirmParameterRequest,
    ConfirmParameterResponseData,
    RegistryParameterOption,
    ReportDetailData,
    ReportExcludeRequest,
    ReportListData,
    ReportReviewDetailData,
    ReportSummaryItem,
    ReportUploadData,
    ResultReviewEventView,
    ReviewQueueData,
)
from app.dependencies import (
    get_current_user,
    get_explanation_app_service,
    get_report_app_service,
)
from database.models import StoredUser
from services.application.explanation_app_service import ExplanationAppService
from services.application.report_service import ReportAppService

router = APIRouter(prefix="/api/v1/reports", tags=["reports"])


@router.post(
    "/upload",
    response_model=ApiResponse[ReportUploadData],
    status_code=status.HTTP_201_CREATED,
)
async def upload_report(
    file: UploadFile = File(...),
    report_date: datetime.date | None = Form(default=None),
    current_user: StoredUser = Depends(get_current_user),
    report_service: ReportAppService = Depends(get_report_app_service),
) -> ApiResponse[ReportUploadData]:
    """Upload and process a digital laboratory PDF report."""
    data = await report_service.upload_report(
        user_id=current_user.id,
        upload=file,
        report_date=report_date,
    )
    return ApiResponse[ReportUploadData](
        success=True,
        data=data,
        message="Report uploaded and processed successfully.",
    )


@router.get("", response_model=ApiResponse[ReportListData])
def list_reports(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    current_user: StoredUser = Depends(get_current_user),
    report_service: ReportAppService = Depends(get_report_app_service),
) -> ApiResponse[ReportListData]:
    """List laboratory reports owned by the authenticated user."""
    data = report_service.list_reports(
        user_id=current_user.id,
        page=page,
        page_size=page_size,
    )
    return ApiResponse[ReportListData](success=True, data=data)


@router.get("/review/queue", response_model=ApiResponse[ReviewQueueData])
def get_review_queue(
    report_id: int | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    current_user: StoredUser = Depends(get_current_user),
    report_service: ReportAppService = Depends(get_report_app_service),
) -> ApiResponse[ReviewQueueData]:
    """List unresolved laboratory results requiring human review."""
    data = report_service.get_review_queue(
        user_id=current_user.id,
        report_id=report_id,
        page=page,
        page_size=page_size,
    )
    return ApiResponse[ReviewQueueData](success=True, data=data)


@router.get(
    "/parameters/search",
    response_model=ApiResponse[list[RegistryParameterOption]],
)
def search_registry_parameters(
    q: str = Query(default="", max_length=100),
    limit: int = Query(default=50, ge=1, le=100),
    current_user: StoredUser = Depends(get_current_user),
    report_service: ReportAppService = Depends(get_report_app_service),
) -> ApiResponse[list[RegistryParameterOption]]:
    """Search active canonical parameters in the SQLite parameter registry."""
    _ = current_user
    data = report_service.search_registry_parameters(query=q, limit=limit)
    return ApiResponse[list[RegistryParameterOption]](success=True, data=data)


@router.get(
    "/review/events",
    response_model=ApiResponse[list[ResultReviewEventView]],
)
def list_review_events(
    report_id: int | None = Query(default=None),
    result_id: int | None = Query(default=None),
    current_user: StoredUser = Depends(get_current_user),
    report_service: ReportAppService = Depends(get_report_app_service),
) -> ApiResponse[list[ResultReviewEventView]]:
    """Retrieve append-only parameter confirmation audit history."""
    data = report_service.get_review_history(
        user_id=current_user.id,
        report_id=report_id,
        result_id=result_id,
    )
    return ApiResponse[list[ResultReviewEventView]](success=True, data=data)


@router.get("/{report_id}/review", response_model=ApiResponse[ReportReviewDetailData])
def get_report_review_detail(
    report_id: int,
    current_user: StoredUser = Depends(get_current_user),
    report_service: ReportAppService = Depends(get_report_app_service),
) -> ApiResponse[ReportReviewDetailData]:
    """Fetch reviewable items, unparsed rows, and audit history for one report."""
    data = report_service.get_report_review_detail(
        user_id=current_user.id,
        report_id=report_id,
    )
    return ApiResponse[ReportReviewDetailData](success=True, data=data)


@router.post(
    "/{report_id}/results/{result_id}/resolve",
    response_model=ApiResponse[ConfirmParameterResponseData],
)
def resolve_result_parameter(
    report_id: int,
    result_id: int,
    payload: ConfirmParameterRequest,
    current_user: StoredUser = Depends(get_current_user),
    report_service: ReportAppService = Depends(get_report_app_service),
) -> ApiResponse[ConfirmParameterResponseData]:
    """Explicitly confirm a canonical parameter_id for an unresolved result."""
    data = report_service.confirm_result_parameter(
        user_id=current_user.id,
        report_id=report_id,
        result_id=result_id,
        parameter_id=payload.parameter_id,
        reviewer_note=payload.reviewer_note,
    )
    return ApiResponse[ConfirmParameterResponseData](
        success=True,
        data=data,
        message="Parameter mapping confirmed.",
    )


@router.get("/{report_id}", response_model=ApiResponse[ReportDetailData])
def get_report(
    report_id: int,
    current_user: StoredUser = Depends(get_current_user),
    report_service: ReportAppService = Depends(get_report_app_service),
) -> ApiResponse[ReportDetailData]:
    """Fetch a report's metadata, structured lab results, and linked explanations."""
    data = report_service.get_report_detail(
        user_id=current_user.id,
        report_id=report_id,
    )
    return ApiResponse[ReportDetailData](success=True, data=data)


@router.patch("/{report_id}/exclude", response_model=ApiResponse[ReportSummaryItem])
def exclude_report(
    report_id: int,
    payload: ReportExcludeRequest,
    current_user: StoredUser = Depends(get_current_user),
    report_service: ReportAppService = Depends(get_report_app_service),
) -> ApiResponse[ReportSummaryItem]:
    """Mark an owned report as excluded or included in longitudinal memory."""
    summary = report_service.set_report_excluded(
        user_id=current_user.id,
        report_id=report_id,
        excluded=payload.excluded,
    )
    return ApiResponse[ReportSummaryItem](
        success=True,
        data=summary,
        message="Report exclusion status updated.",
    )


@router.delete("/{report_id}", response_model=ApiResponse[dict[str, bool]])
def delete_report(
    report_id: int,
    current_user: StoredUser = Depends(get_current_user),
    report_service: ReportAppService = Depends(get_report_app_service),
) -> ApiResponse[dict[str, bool]]:
    """Delete an owned report and rebuild longitudinal memory."""
    report_service.delete_report(user_id=current_user.id, report_id=report_id)
    return ApiResponse[dict[str, bool]](
        success=True,
        data={"deleted": True},
        message="Report deleted successfully.",
    )


@router.post(
    "/{report_id}/explanations/generate",
    response_model=ApiResponse[ReportExplanationView],
)
def generate_report_explanation_route(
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


@router.get(
    "/{report_id}/explanations",
    response_model=ApiResponse[list[ReportExplanationView]],
)
def list_report_explanation_history_route(
    report_id: int,
    current_user: StoredUser = Depends(get_current_user),
    service: ExplanationAppService = Depends(get_explanation_app_service),
) -> ApiResponse[list[ReportExplanationView]]:
    """Return all report-level explanation versions for an owned report."""
    data = service.list_report_explanation_history(
        user_id=current_user.id,
        report_id=report_id,
    )
    return ApiResponse[list[ReportExplanationView]](success=True, data=data)


@router.get(
    "/{report_id}/explanations/latest",
    response_model=ApiResponse[ReportExplanationView],
)
def get_latest_report_explanation_route(
    report_id: int,
    current_user: StoredUser = Depends(get_current_user),
    service: ExplanationAppService = Depends(get_explanation_app_service),
) -> ApiResponse[ReportExplanationView]:
    """Return the latest report-level explanation for an owned report."""
    data = service.get_latest_report_explanation(
        user_id=current_user.id,
        report_id=report_id,
    )
    return ApiResponse[ReportExplanationView](success=True, data=data)


@router.get(
    "/{report_id}/explanations/{explanation_id}",
    response_model=ApiResponse[ReportExplanationView],
)
def get_report_explanation_by_id_route(
    report_id: int,
    explanation_id: int,
    current_user: StoredUser = Depends(get_current_user),
    service: ExplanationAppService = Depends(get_explanation_app_service),
) -> ApiResponse[ReportExplanationView]:
    """Return a single report-level explanation by id for an owned report."""
    data = service.get_report_explanation_by_id(
        user_id=current_user.id,
        report_id=report_id,
        explanation_id=explanation_id,
    )
    return ApiResponse[ReportExplanationView](success=True, data=data)

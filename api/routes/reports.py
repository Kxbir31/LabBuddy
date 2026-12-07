"""Report management and laboratory result viewer routes."""

import datetime

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status

from api.schemas.common import ApiResponse
from api.schemas.reports import (
    ReportDetailData,
    ReportExcludeRequest,
    ReportListData,
    ReportSummaryItem,
    ReportUploadData,
)
from app.dependencies import get_current_user, get_report_app_service
from database.models import StoredUser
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

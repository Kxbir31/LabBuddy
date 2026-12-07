"""Dashboard and longitudinal analytics routes."""

import datetime

from fastapi import APIRouter, Depends, Query

from api.schemas.analytics import (
    DashboardData,
    TestAnalyticsData,
    TrackedTestSummary,
)
from api.schemas.common import ApiResponse
from app.dependencies import get_analytics_service, get_current_user
from database.models import StoredUser
from services.application.analytics_service import AnalyticsService

router = APIRouter(prefix="/api/v1/analytics", tags=["analytics"])


@router.get("/dashboard", response_model=ApiResponse[DashboardData])
def get_dashboard(
    current_user: StoredUser = Depends(get_current_user),
    service: AnalyticsService = Depends(get_analytics_service),
) -> ApiResponse[DashboardData]:
    """Return user-scoped dashboard metrics without any arbitrary health score."""
    data = service.get_dashboard(current_user.id)
    return ApiResponse[DashboardData](success=True, data=data)


@router.get("/tests", response_model=ApiResponse[list[TrackedTestSummary]])
def list_tracked_tests(
    current_user: StoredUser = Depends(get_current_user),
    service: AnalyticsService = Depends(get_analytics_service),
) -> ApiResponse[list[TrackedTestSummary]]:
    """List all verified tests tracked for the authenticated user."""
    data = service.list_tracked_tests(current_user.id)
    return ApiResponse[list[TrackedTestSummary]](success=True, data=data)


@router.get("/tests/{test_id}", response_model=ApiResponse[TestAnalyticsData])
def get_test_analytics(
    test_id: str,
    start_date: datetime.date | None = Query(default=None),
    end_date: datetime.date | None = Query(default=None),
    current_user: StoredUser = Depends(get_current_user),
    service: AnalyticsService = Depends(get_analytics_service),
) -> ApiResponse[TestAnalyticsData]:
    """Return longitudinal measurements, comparisons, and profile for one test."""
    data = service.get_test_analytics(
        user_id=current_user.id,
        test_id=test_id,
        start_date=start_date,
        end_date=end_date,
    )
    return ApiResponse[TestAnalyticsData](success=True, data=data)

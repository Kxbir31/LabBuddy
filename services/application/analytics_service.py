"""Application service for dashboard summaries and longitudinal test analytics."""

import datetime

from agents.explanation_service import is_explanation_stale
from api.schemas.analytics import (
    ANALYTICS_DISCLAIMER,
    AnalyticsMeasurementPoint,
    DashboardData,
    DashboardLatestResultItem,
    DashboardTrendItem,
    DerivedProfileSummary,
    LatestVsPreviousComparison,
    TestAnalyticsData,
    TrackedTestSummary,
    TransitionSummaryItem,
)
from app.exceptions import ResourceNotFoundError
from database.models import HistoryPoint
from database.repository import ReportRepository
from services.result_schemas import ResultStatus
from services.test_catalog import load_catalog


class AnalyticsService:
    """Computes user-scoped dashboard metrics and longitudinal test comparisons."""

    def __init__(self, repository: ReportRepository) -> None:
        self.repository = repository
        self._catalog_names = {
            entry.test_id: entry.canonical_name for entry in load_catalog()
        }

    def get_dashboard(self, user_id: str) -> DashboardData:
        """Build overview dashboard metrics without inventing a global health score."""
        reports = self.repository.list_reports(user_id)
        active_reports = [r for r in reports if not r.is_excluded]
        latest_report_date = active_reports[-1].report_date if active_reports else None

        test_ids = self.repository.get_user_test_ids(user_id)
        latest_items: list[DashboardLatestResultItem] = []
        high_items: list[DashboardLatestResultItem] = []
        low_items: list[DashboardLatestResultItem] = []
        other_items: list[DashboardLatestResultItem] = []
        normal_items: list[DashboardLatestResultItem] = []
        trends: list[DashboardTrendItem] = []

        for tid in test_ids:
            history = self.repository.get_user_test_history(user_id, tid)
            if not history:
                continue
            latest = history[-1]
            test_name = self._catalog_names.get(tid, latest.original_name)
            item = DashboardLatestResultItem(
                test_id=tid,
                test_name=test_name,
                report_id=latest.report_id,
                report_date=latest.report_date,
                value=latest.value,
                value_text=str(latest.value) if latest.value is not None else "",
                unit=latest.unit,
                ref_original_text=latest.ref_original_text,
                status=latest.status,
                is_lab_critical=latest.is_lab_critical,
            )
            latest_items.append(item)
            if latest.status == ResultStatus.HIGH:
                high_items.append(item)
            elif latest.status == ResultStatus.LOW:
                low_items.append(item)
            elif latest.status == ResultStatus.NORMAL:
                normal_items.append(item)
            else:
                other_items.append(item)

            profile = self.repository.get_test_profile(user_id, tid)
            latest_note = self.repository.get_latest_explanation(user_id, tid)
            note_stale = (
                is_explanation_stale(self.repository, latest_note)
                if latest_note is not None
                else False
            )
            if profile is not None:
                trends.append(
                    DashboardTrendItem(
                        test_id=tid,
                        test_name=test_name,
                        times_seen=profile.times_seen,
                        current_status=profile.current_status,
                        watch_state=profile.watch_state,
                        latest_date=latest.report_date,
                        has_stale_explanation=note_stale,
                    )
                )

        for bucket in (latest_items, high_items, low_items, other_items, normal_items):
            bucket.sort(key=lambda x: (x.report_date, x.report_id), reverse=True)
        abnormal_items = high_items + low_items

        seen_note_ids: set[int] = set()
        stale_count = 0
        for rep in reports:
            for note in self.repository.get_explanations_for_report(user_id, rep.id):
                if note.id in seen_note_ids:
                    continue
                seen_note_ids.add(note.id)
                if is_explanation_stale(self.repository, note):
                    stale_count += 1
            rep_note = self.repository.get_latest_report_explanation(user_id, rep.id)
            if rep_note is not None:
                seen_note_ids.add(-rep_note.id)
                if rep.is_excluded or not self.repository.are_report_ids_active(
                    user_id, rep_note.report_ids
                ):
                    stale_count += 1

        return DashboardData(
            total_reports=len(reports),
            active_reports=len(active_reports),
            latest_report_date=latest_report_date,
            tracked_tests_count=len(test_ids),
            high_results=high_items,
            low_results=low_items,
            other_results=other_items,
            normal_results=normal_items,
            latest_abnormal_results=abnormal_items[:20],
            recently_updated_tests=latest_items[:20],
            available_trends=trends,
            explanations_total=len(seen_note_ids),
            explanations_stale=stale_count,
        )

    def list_tracked_tests(self, user_id: str) -> list[TrackedTestSummary]:
        """List all verified tests tracked for user_id."""
        summaries: list[TrackedTestSummary] = []
        for tid in self.repository.get_user_test_ids(user_id):
            history = self.repository.get_user_test_history(user_id, tid)
            if not history:
                continue
            units = {p.unit_normalized for p in history if p.unit_normalized}
            latest = history[-1]
            summaries.append(
                TrackedTestSummary(
                    test_id=tid,
                    test_name=self._catalog_names.get(tid, latest.original_name),
                    observation_count=len(history),
                    latest_date=latest.report_date,
                    latest_status=latest.status,
                    has_history=len(history) > 1,
                    unit_consistent=len(units) <= 1,
                )
            )
        return summaries

    def get_test_analytics(
        self,
        user_id: str,
        test_id: str,
        start_date: datetime.date | None = None,
        end_date: datetime.date | None = None,
    ) -> TestAnalyticsData:
        """Compute longitudinal measurements, comparisons, and profile for one test."""
        full_history = self.repository.get_user_test_history(user_id, test_id)
        if not full_history:
            raise ResourceNotFoundError(
                f"No verified history found for test '{test_id}'."
            )

        filtered = [
            p
            for p in full_history
            if (start_date is None or p.report_date >= start_date)
            and (end_date is None or p.report_date <= end_date)
        ]

        test_name = self._catalog_names.get(test_id, full_history[-1].original_name)
        measurements: list[AnalyticsMeasurementPoint] = []
        intervals: list[int] = []

        for idx, pt in enumerate(filtered):
            days_since = (
                (pt.report_date - filtered[idx - 1].report_date).days
                if idx > 0
                else None
            )
            if days_since is not None:
                intervals.append(days_since)
            measurements.append(
                AnalyticsMeasurementPoint(
                    report_id=pt.report_id,
                    report_date=pt.report_date,
                    lab_name=pt.lab_name,
                    value=pt.value,
                    value_canonical=pt.value_canonical,
                    unit=pt.unit,
                    unit_normalized=pt.unit_normalized,
                    ref_original_text=pt.ref_original_text,
                    ref_type=pt.ref_type,
                    ref_low_canonical=pt.ref_low_canonical,
                    ref_high_canonical=pt.ref_high_canonical,
                    status=pt.status,
                    days_since_previous=days_since,
                )
            )

        units_seen = sorted({p.unit_normalized for p in filtered if p.unit_normalized})
        unit_mismatch = len(units_seen) > 1
        irregular = len(intervals) >= 2 and (max(intervals) - min(intervals) > 14)

        comparison = self._build_comparison(filtered)
        profile = self.repository.get_test_profile(user_id, test_id)
        derived_profile = (
            DerivedProfileSummary(
                times_seen=profile.times_seen,
                times_abnormal=profile.times_abnormal,
                baseline_value_canonical=profile.baseline_value_canonical,
                current_status=profile.current_status,
                streak_length=profile.streak_length,
                watch_state=profile.watch_state,
            )
            if profile is not None
            else None
        )

        transitions = [
            TransitionSummaryItem(
                report_id=tr.report_id,
                previous_report_id=tr.previous_report_id,
                label=tr.label,
                previous_status=tr.previous_status,
                current_status=tr.current_status,
                absolute_change=tr.absolute_change,
                percent_change=tr.percent_change,
                range_differs=tr.range_differs,
            )
            for tr in self.repository.get_change_log(user_id, test_id=test_id)
        ]

        return TestAnalyticsData(
            test_id=test_id,
            test_name=test_name,
            measurements=measurements,
            comparison=comparison,
            unit_mismatch=unit_mismatch,
            canonical_units_seen=units_seen,
            missing_history=len(filtered) < 2,
            irregular_intervals=irregular,
            derived_profile=derived_profile,
            transitions=transitions,
            disclaimer=ANALYTICS_DISCLAIMER,
        )

    def _build_comparison(
        self, points: list[HistoryPoint]
    ) -> LatestVsPreviousComparison | None:
        if len(points) < 2:
            return None
        prev = points[-2]
        curr = points[-1]
        days_between = (curr.report_date - prev.report_date).days

        if (
            prev.unit_normalized is None
            or curr.unit_normalized is None
            or prev.unit_normalized != curr.unit_normalized
        ):
            return LatestVsPreviousComparison(
                latest_date=curr.report_date,
                previous_date=prev.report_date,
                days_between=days_between,
                unit=curr.unit_normalized or curr.unit,
                latest_value=curr.value_canonical,
                previous_value=prev.value_canonical,
                comparable=False,
                incomparable_reason="Measurement units do not match and cannot be combined.",
            )

        if prev.value_canonical is None or curr.value_canonical is None:
            return LatestVsPreviousComparison(
                latest_date=curr.report_date,
                previous_date=prev.report_date,
                days_between=days_between,
                unit=curr.unit_normalized,
                latest_value=curr.value_canonical,
                previous_value=prev.value_canonical,
                comparable=False,
                incomparable_reason="Missing numeric canonical measurement for comparison.",
            )

        abs_diff = round(curr.value_canonical - prev.value_canonical, 4)
        pct_diff = (
            round((abs_diff / prev.value_canonical) * 100.0, 2)
            if prev.value_canonical != 0
            else None
        )
        return LatestVsPreviousComparison(
            latest_date=curr.report_date,
            previous_date=prev.report_date,
            days_between=days_between,
            unit=curr.unit_normalized,
            latest_value=curr.value_canonical,
            previous_value=prev.value_canonical,
            absolute_difference=abs_diff,
            percent_difference=pct_diff,
            comparable=True,
            incomparable_reason=None,
        )

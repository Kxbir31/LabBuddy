"""Application service for dashboard summaries and longitudinal test analytics."""

import datetime

from agents.explanation_service import is_explanation_stale
from api.schemas.analytics import (
    ANALYTICS_DISCLAIMER,
    AnalyticsMeasurementPoint,
    DashboardData,
    DashboardLatestResultItem,
    DashboardTrendItem,
    DashboardTrendObservation,
    DerivedProfileSummary,
    LatestVsPreviousComparison,
    TestAnalyticsData,
    TrackedTestSummary,
    TransitionSummaryItem,
)
from app.exceptions import ResourceNotFoundError
from database.models import HistoryPoint
from database.repository import ReportRepository
from memory.profile_builder import _filter_usable_history, build_test_profile
from memory.transition_engine import build_transition
from services.result_schemas import ResultStatus


class AnalyticsService:
    """Computes user-scoped dashboard metrics and longitudinal test comparisons."""

    def __init__(self, repository: ReportRepository) -> None:
        self.repository = repository
        self._catalog_names = {
            entry.parameter_id: entry.canonical_name
            for entry in repository.list_parameters(active_only=False)
        }

    def get_dashboard(self, user_id: str) -> DashboardData:
        """Build overview dashboard metrics without inventing a global health score."""
        reports = self.repository.list_reports(user_id)
        active_reports = [r for r in reports if not r.is_excluded]
        latest_report_date = active_reports[-1].report_date if active_reports else None

        histories = self.repository.get_all_user_test_histories(user_id)
        profiles = self.repository.get_all_user_test_profiles(user_id)

        latest_items: list[DashboardLatestResultItem] = []
        high_items: list[DashboardLatestResultItem] = []
        low_items: list[DashboardLatestResultItem] = []
        other_items: list[DashboardLatestResultItem] = []
        normal_items: list[DashboardLatestResultItem] = []
        trends: list[DashboardTrendItem] = []

        for tid, history in histories.items():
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

            profile = profiles.get(tid)
            if profile is None and _filter_usable_history(tid, history):
                profile = build_test_profile(user_id, tid, history)
            latest_note = self.repository.get_latest_explanation(user_id, tid)
            note_stale = (
                is_explanation_stale(self.repository, latest_note)
                if latest_note is not None
                else False
            )

            numeric_pts = [
                pt
                for pt in history
                if pt.value is not None and pt.value_canonical is not None
            ]
            if numeric_pts:
                units_seen = {
                    pt.unit_normalized for pt in numeric_pts if pt.unit_normalized
                }
                unit_mismatch = len(units_seen) > 1
                canonical_unit = (
                    next(iter(units_seen))
                    if len(units_seen) == 1
                    else numeric_pts[-1].unit_normalized
                )
                latest_num = numeric_pts[-1]
                prev_num = numeric_pts[-2] if len(numeric_pts) >= 2 else None
                comp = self._build_comparison(numeric_pts) if len(numeric_pts) >= 2 else None
                comparable_change = bool(comp is not None and comp.comparable)
                abs_change = comp.absolute_difference if comparable_change and comp else None
                pct_change = comp.percent_difference if comparable_change and comp else None

                if unit_mismatch:
                    lowest_val = None
                    highest_val = None
                else:
                    vals = [float(pt.value_canonical) for pt in numeric_pts if pt.value_canonical is not None]
                    lowest_val = min(vals) if vals else None
                    highest_val = max(vals) if vals else None

                first_low = numeric_pts[0].ref_low_canonical
                first_high = numeric_pts[0].ref_high_canonical
                ref_consistent = (
                    not unit_mismatch
                    and first_low is not None
                    and first_high is not None
                    and all(
                        pt.ref_low_canonical == first_low
                        and pt.ref_high_canonical == first_high
                        for pt in numeric_pts
                    )
                )

                obs_list = [
                    DashboardTrendObservation(
                        report_id=pt.report_id,
                        file_name=pt.file_name,
                        report_date=pt.report_date,
                        value=float(pt.value),
                        value_canonical=float(pt.value_canonical),
                        unit=pt.unit,
                        unit_normalized=pt.unit_normalized,
                        ref_original_text=pt.ref_original_text,
                        ref_low_canonical=pt.ref_low_canonical,
                        ref_high_canonical=pt.ref_high_canonical,
                        status=pt.status,
                    )
                    for pt in numeric_pts
                    if pt.value is not None and pt.value_canonical is not None
                ]

                if latest_num.status == ResultStatus.HIGH:
                    priority_rank = 1
                elif latest_num.status == ResultStatus.LOW:
                    priority_rank = 2
                elif latest_num.status == ResultStatus.NORMAL:
                    status_changed = (
                        prev_num is not None and prev_num.status != ResultStatus.NORMAL
                    )
                    value_changed = (
                        comparable_change
                        and abs_change is not None
                        and abs_change != 0
                    )
                    priority_rank = 3 if (status_changed or value_changed) else 4
                else:
                    priority_rank = 5

                trends.append(
                    DashboardTrendItem(
                        test_id=tid,
                        test_name=test_name,
                        times_seen=len(numeric_pts),
                        current_status=latest_num.status,
                        watch_state=profile.watch_state if profile else "single_observation",
                        latest_date=latest_num.report_date,
                        has_stale_explanation=note_stale,
                        latest_value=float(latest_num.value_canonical),
                        latest_value_text=str(latest_num.value),
                        previous_value=float(prev_num.value_canonical)
                        if prev_num is not None and prev_num.value_canonical is not None
                        else None,
                        previous_date=prev_num.report_date if prev_num else None,
                        unit=latest_num.unit,
                        canonical_unit=canonical_unit,
                        ref_original_text=latest_num.ref_original_text,
                        ref_low=first_low if ref_consistent else latest_num.ref_low_canonical,
                        ref_high=first_high if ref_consistent else latest_num.ref_high_canonical,
                        reference_range_consistent=ref_consistent,
                        unit_mismatch=unit_mismatch,
                        comparable_change=comparable_change,
                        absolute_change=abs_change,
                        percent_change=pct_change,
                        lowest_value=lowest_val,
                        highest_value=highest_val,
                        priority_rank=priority_rank,
                        observations=obs_list,
                    )
                )

        trends.sort(
            key=lambda tr: (
                tr.priority_rank,
                -(tr.latest_date.toordinal() if tr.latest_date else 0),
                -tr.times_seen,
                tr.test_name.lower(),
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
            tracked_tests_count=len(histories),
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
        if profile is None and _filter_usable_history(test_id, full_history):
            profile = build_test_profile(user_id, test_id, full_history)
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

        stored_transitions = self.repository.get_change_log(user_id, test_id=test_id)
        if not stored_transitions and len(full_history) >= 2:
            computed_transitions = []
            for idx in range(1, len(full_history)):
                tr = build_transition(full_history[idx - 1], full_history[idx])
                if tr is not None:
                    computed_transitions.append(tr)
            stored_transitions = computed_transitions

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
            for tr in stored_transitions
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

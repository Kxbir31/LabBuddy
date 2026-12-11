"""Deterministic SQL+Python longitudinal query service (ADK-tool-ready)."""

import datetime
import math

from database.models import HistoryPoint, ParameterRegistryEntry
from database.repository import ReportRepository
from memory.comparability import (
    _is_eligible_point,
    are_results_comparable,
    reference_ranges_differ,
)
from memory.query_schemas import (
    AbnormalParameterItem,
    LatestAbnormalQueryResult,
    LatestObservationItem,
    LatestObservationsQueryResult,
    LongitudinalObservation,
    ObservationComparisonDetail,
    ObservationProvenance,
    ParameterComparisonQueryResult,
    ParameterHistoryQueryResult,
    ParameterProfileQueryResult,
    ParameterTransitionsQueryResult,
    SnapshotItem,
    TransitionItem,
    UserSnapshotQueryResult,
)
from memory.transition_engine import TRANSITION_LABELS
from services.result_schemas import ParseStatus, ResultStatus

MAX_QUERY_LIMIT = 500
ABNORMAL_STATUSES = frozenset({ResultStatus.HIGH, ResultStatus.LOW})


def _validate_date_range(
    start_date: datetime.date | None, end_date: datetime.date | None
) -> None:
    if start_date is not None and end_date is not None and start_date > end_date:
        raise ValueError("start_date must be on or before end_date.")


def _validate_limit(limit: int | None) -> None:
    if limit is not None and (limit <= 0 or limit > MAX_QUERY_LIMIT):
        raise ValueError(f"limit must be between 1 and {MAX_QUERY_LIMIT}.")


def _to_observation(
    point: HistoryPoint, param: ParameterRegistryEntry | None
) -> LongitudinalObservation:
    """Convert a repository HistoryPoint into a structured LongitudinalObservation."""
    canonical_name = (
        param.canonical_name if param is not None else point.canonical_name
    )
    canonical_unit = (
        param.canonical_unit if param is not None else point.canonical_unit
    )
    return LongitudinalObservation(
        result_id=point.result_id,
        report_id=point.report_id,
        report_date=point.report_date,
        lab_name=point.lab_name,
        original_name=point.original_name,
        parameter_id=point.parameter_id,
        canonical_name=canonical_name,
        value=point.value,
        value_text=point.value_text,
        unit=point.unit,
        unit_normalized=point.unit_normalized,
        value_canonical=point.value_canonical,
        canonical_unit=canonical_unit,
        ref_original_text=point.ref_original_text,
        ref_low_canonical=point.ref_low_canonical,
        ref_high_canonical=point.ref_high_canonical,
        status=point.status,
        parse_status=point.parse_status,
        lab_flag=point.lab_flag,
        is_lab_critical=point.is_lab_critical,
        is_excluded=point.is_excluded,
        date_source=point.date_source,
        provenance=ObservationProvenance(
            report_id=point.report_id,
            report_date=point.report_date,
            lab_name=point.lab_name,
            file_name=point.file_name,
            date_source=point.date_source,
            source_page=point.source_page,
            source_position=point.source_position,
            source_method=point.source_method,
            source_raw_text=point.source_raw_text,
        ),
    )


def _incomparability_reason(previous: HistoryPoint, current: HistoryPoint) -> str:
    """Explain deterministically why two HistoryPoints are not comparable."""
    if previous.is_excluded or current.is_excluded:
        return "One or more observations belong to an excluded report."
    if (
        previous.parse_status != ParseStatus.VERIFIED
        or current.parse_status != ParseStatus.VERIFIED
    ):
        return "One or more observations are not VERIFIED."
    if previous.parameter_id != current.parameter_id:
        return "Observations belong to different canonical parameters."
    if previous.unit_normalized is None or current.unit_normalized is None:
        return "Canonical unit conversion is unavailable for one or more observations."
    if previous.value_canonical is None or current.value_canonical is None:
        return "Canonical numeric value is unavailable for one or more observations."
    if previous.unit_normalized != current.unit_normalized:
        return (
            f"Incompatible normalized units: '{previous.unit_normalized}' vs "
            f"'{current.unit_normalized}'."
        )
    if not _is_eligible_point(previous) or not _is_eligible_point(current):
        return "One or more observations have an ineligible status for comparison."
    return "Observations are not comparable."


def _compute_comparison(
    previous: HistoryPoint, current: HistoryPoint
) -> tuple[ObservationComparisonDetail, list[str]]:
    """Compare two HistoryPoints using memory/comparability.py and deterministic math."""
    limitations: list[str] = []
    if not are_results_comparable(previous, current):
        reason = _incomparability_reason(previous, current)
        limitations.append(reason)
        return (
            ObservationComparisonDetail(
                comparable=False,
                incomparable_reason=reason,
                previous_status=previous.status,
                current_status=current.status,
                previous_ref_original_text=previous.ref_original_text,
                current_ref_original_text=current.ref_original_text,
            ),
            limitations,
        )

    prev_val = float(previous.value_canonical)  # type: ignore[arg-type]
    curr_val = float(current.value_canonical)  # type: ignore[arg-type]
    abs_change = curr_val - prev_val
    if math.isclose(prev_val, 0.0, rel_tol=0.0, abs_tol=1e-12):
        pct_change: float | None = None
        limitations.append(
            "Percentage change is undefined when the previous canonical value is zero."
        )
    else:
        pct_change = (abs_change / prev_val) * 100.0

    if math.isclose(abs_change, 0.0, rel_tol=0.0, abs_tol=1e-12):
        direction = "unchanged"
    elif abs_change > 0.0:
        direction = "increased"
    else:
        direction = "decreased"

    range_differs = reference_ranges_differ(previous, current)
    if range_differs:
        limitations.append(
            "Reference ranges differ between the previous and current reports."
        )

    return (
        ObservationComparisonDetail(
            comparable=True,
            incomparable_reason=None,
            previous_value_canonical=prev_val,
            current_value_canonical=curr_val,
            unit=current.unit_normalized,
            absolute_change=abs_change,
            percent_change=pct_change,
            direction=direction,
            previous_status=previous.status,
            current_status=current.status,
            status_transition=TRANSITION_LABELS.get(
                (previous.status, current.status)
            ),
            previous_ref_original_text=previous.ref_original_text,
            current_ref_original_text=current.ref_original_text,
            range_differs=range_differs,
        ),
        limitations,
    )


class LongitudinalQueryService:
    """Deterministic SQL+Python query service for longitudinal laboratory memory."""

    def __init__(self, repository: ReportRepository) -> None:
        self.repository = repository

    def get_parameter_history(
        self,
        user_id: str,
        parameter_id: str,
        start_date: datetime.date | None = None,
        end_date: datetime.date | None = None,
        include_excluded: bool = False,
        verified_only: bool = True,
        limit: int | None = None,
    ) -> ParameterHistoryQueryResult:
        """Retrieve chronological observations for one canonical parameter_id."""
        _validate_date_range(start_date, end_date)
        _validate_limit(limit)

        param = self.repository.get_parameter(parameter_id)
        if param is None:
            return ParameterHistoryQueryResult(
                parameter_id=parameter_id,
                history_available=False,
                limitations=[
                    f"Unknown parameter_id '{parameter_id}' in parameter_registry."
                ],
            )

        points = self.repository.query_parameter_history(
            user_id=user_id,
            parameter_id=parameter_id,
            start_date=start_date,
            end_date=end_date,
            include_excluded=include_excluded,
            verified_only=verified_only,
            limit=limit,
        )

        verified_obs: list[LongitudinalObservation] = []
        unverified_obs: list[LongitudinalObservation] = []
        for pt in points:
            obs = _to_observation(pt, param)
            if pt.parse_status == ParseStatus.VERIFIED:
                verified_obs.append(obs)
            else:
                unverified_obs.append(obs)

        limitations: list[str] = []
        if not param.is_active:
            limitations.append(
                f"Parameter '{parameter_id}' is inactive for new mappings; historical observations remain accessible."
            )
        if not verified_obs and not unverified_obs:
            limitations.append("No matching observations found for this parameter.")
        if unverified_obs:
            limitations.append(
                f"{len(unverified_obs)} unverified observation(s) are kept separate from verified history."
            )

        return ParameterHistoryQueryResult(
            parameter_id=param.parameter_id,
            parameter_name=param.canonical_name,
            category=param.category,
            canonical_unit=param.canonical_unit,
            is_active=param.is_active,
            history_available=bool(verified_obs),
            observations=verified_obs,
            unverified_observations=unverified_obs,
            limitations=limitations,
        )

    def get_latest_observations(
        self,
        user_id: str,
        parameter_ids: list[str],
        as_of_date: datetime.date | None = None,
    ) -> LatestObservationsQueryResult:
        """Return the latest eligible verified observation at or before as_of_date per parameter."""
        if not parameter_ids:
            raise ValueError("parameter_ids must contain at least one parameter_id.")

        items: list[LatestObservationItem] = []
        for pid in parameter_ids:
            param = self.repository.get_parameter(pid)
            if param is None:
                items.append(
                    LatestObservationItem(
                        parameter_id=pid,
                        history_available=False,
                        limitations=[
                            f"Unknown parameter_id '{pid}' in parameter_registry."
                        ],
                    )
                )
                continue

            points = self.repository.query_parameter_history(
                user_id=user_id,
                parameter_id=pid,
                end_date=as_of_date,
                include_excluded=False,
                verified_only=True,
                limit=1,
            )
            if not points:
                items.append(
                    LatestObservationItem(
                        parameter_id=param.parameter_id,
                        parameter_name=param.canonical_name,
                        category=param.category,
                        canonical_unit=param.canonical_unit,
                        is_active=param.is_active,
                        history_available=False,
                        limitations=["No eligible verified observation found."],
                    )
                )
                continue

            obs = _to_observation(points[-1], param)
            item_lims: list[str] = []
            if not param.is_active:
                item_lims.append(
                    f"Parameter '{pid}' is inactive; historical observation returned."
                )
            items.append(
                LatestObservationItem(
                    parameter_id=param.parameter_id,
                    parameter_name=param.canonical_name,
                    category=param.category,
                    canonical_unit=param.canonical_unit,
                    is_active=param.is_active,
                    history_available=True,
                    observation=obs,
                    limitations=item_lims,
                )
            )

        return LatestObservationsQueryResult(as_of_date=as_of_date, items=items)

    def compare_parameter_observations(
        self,
        user_id: str,
        parameter_id: str,
        current_report_id: int | None = None,
        previous_report_id: int | None = None,
    ) -> ParameterComparisonQueryResult:
        """Compare two eligible observations of one parameter (defaults to two latest)."""
        param = self.repository.get_parameter(parameter_id)
        if param is None:
            return ParameterComparisonQueryResult(
                parameter_id=parameter_id,
                comparison_available=False,
                limitations=[
                    f"Unknown parameter_id '{parameter_id}' in parameter_registry."
                ],
            )

        if current_report_id is not None and previous_report_id is not None:
            curr_pts = self.repository.get_report_observation_for_parameter(
                user_id, current_report_id, parameter_id, include_excluded=False, verified_only=True
            )
            prev_pts = self.repository.get_report_observation_for_parameter(
                user_id, previous_report_id, parameter_id, include_excluded=False, verified_only=True
            )
            if not curr_pts or not prev_pts:
                return ParameterComparisonQueryResult(
                    parameter_id=param.parameter_id,
                    parameter_name=param.canonical_name,
                    comparison_available=False,
                    current_observation=(
                        _to_observation(curr_pts[-1], param) if curr_pts else None
                    ),
                    previous_observation=(
                        _to_observation(prev_pts[-1], param) if prev_pts else None
                    ),
                    limitations=[
                        "Requested report observation(s) are missing, excluded, unverified, or not owned by user."
                    ],
                )
            prev_pt, curr_pt = prev_pts[-1], curr_pts[-1]
        elif current_report_id is not None or previous_report_id is not None:
            raise ValueError(
                "Both current_report_id and previous_report_id must be provided together, or neither."
            )
        else:
            all_pts = self.repository.query_parameter_history(
                user_id=user_id,
                parameter_id=parameter_id,
                include_excluded=False,
                verified_only=True,
            )
            if len(all_pts) < 2:
                return ParameterComparisonQueryResult(
                    parameter_id=param.parameter_id,
                    parameter_name=param.canonical_name,
                    comparison_available=False,
                    current_observation=(
                        _to_observation(all_pts[-1], param) if all_pts else None
                    ),
                    limitations=[
                        "At least two eligible verified observations are required for comparison."
                    ],
                )
            prev_pt, curr_pt = all_pts[-2], all_pts[-1]

        comp, lims = _compute_comparison(prev_pt, curr_pt)
        return ParameterComparisonQueryResult(
            parameter_id=param.parameter_id,
            parameter_name=param.canonical_name,
            comparison_available=comp.comparable,
            current_observation=_to_observation(curr_pt, param),
            previous_observation=_to_observation(prev_pt, param),
            comparison=comp,
            limitations=lims,
        )

    def get_user_snapshot(
        self,
        user_id: str,
        parameter_ids: list[str] | None = None,
        as_of_date: datetime.date | None = None,
    ) -> UserSnapshotQueryResult:
        """Return latest observation + optional prior difference for requested or all tracked parameters."""
        target_ids = (
            parameter_ids
            if parameter_ids is not None
            else self.repository.get_user_test_ids(user_id)
        )
        items: list[SnapshotItem] = []

        for pid in target_ids:
            param = self.repository.get_parameter(pid)
            if param is None:
                items.append(
                    SnapshotItem(
                        parameter_id=pid,
                        history_available=False,
                        limitations=[
                            f"Unknown parameter_id '{pid}' in parameter_registry."
                        ],
                    )
                )
                continue

            pts = self.repository.query_parameter_history(
                user_id=user_id,
                parameter_id=pid,
                end_date=as_of_date,
                include_excluded=False,
                verified_only=True,
                limit=2,
            )
            if not pts:
                items.append(
                    SnapshotItem(
                        parameter_id=param.parameter_id,
                        canonical_name=param.canonical_name,
                        category=param.category,
                        canonical_unit=param.canonical_unit,
                        is_active=param.is_active,
                        history_available=False,
                        limitations=["No eligible verified observation found."],
                    )
                )
                continue

            latest = pts[-1]
            latest_obs = _to_observation(latest, param)
            prev = pts[-2] if len(pts) >= 2 else None
            abs_diff: float | None = None
            comparable = False
            incomp_reason: str | None = None
            item_lims: list[str] = []

            if prev is not None:
                comp, comp_lims = _compute_comparison(prev, latest)
                comparable = comp.comparable
                abs_diff = comp.absolute_change
                incomp_reason = comp.incomparable_reason
                item_lims.extend(comp_lims)

            items.append(
                SnapshotItem(
                    parameter_id=param.parameter_id,
                    canonical_name=param.canonical_name,
                    category=param.category,
                    canonical_unit=param.canonical_unit,
                    is_active=param.is_active,
                    history_available=True,
                    latest_value=latest.value,
                    latest_value_canonical=latest.value_canonical,
                    latest_unit=latest.unit_normalized or latest.unit,
                    latest_report_date=latest.report_date,
                    lab_name=latest.lab_name,
                    status=latest.status,
                    previous_value=prev.value if prev else None,
                    previous_value_canonical=prev.value_canonical if prev else None,
                    previous_exists=prev is not None,
                    absolute_difference=abs_diff,
                    comparable=comparable,
                    incomparable_reason=incomp_reason,
                    provenance=latest_obs.provenance,
                    limitations=item_lims,
                )
            )

        return UserSnapshotQueryResult(as_of_date=as_of_date, items=items)

    def get_parameter_profile(
        self, user_id: str, parameter_id: str
    ) -> ParameterProfileQueryResult:
        """Retrieve the stored test_profiles summary for (user_id, parameter_id)."""
        param = self.repository.get_parameter(parameter_id)
        if param is None:
            return ParameterProfileQueryResult(
                parameter_id=parameter_id,
                profile_available=False,
                limitations=[
                    f"Unknown parameter_id '{parameter_id}' in parameter_registry."
                ],
            )

        profile = self.repository.get_test_profile(user_id, parameter_id)
        if profile is None:
            return ParameterProfileQueryResult(
                parameter_id=param.parameter_id,
                parameter_name=param.canonical_name,
                profile_available=False,
                limitations=[
                    "No derived longitudinal profile exists for this parameter."
                ],
            )

        return ParameterProfileQueryResult(
            parameter_id=param.parameter_id,
            parameter_name=param.canonical_name,
            profile_available=True,
            times_seen=profile.times_seen,
            times_abnormal=profile.times_abnormal,
            baseline_value_canonical=profile.baseline_value_canonical,
            current_status=profile.current_status,
            streak_length=profile.streak_length,
            first_abnormal_date=profile.first_abnormal_date,
            last_abnormal_date=profile.last_abnormal_date,
            last_report_id=profile.last_report_id,
            watch_state=profile.watch_state,
            updated_at=profile.updated_at,
        )

    def get_parameter_transitions(
        self,
        user_id: str,
        parameter_id: str,
        start_date: datetime.date | None = None,
        end_date: datetime.date | None = None,
        limit: int | None = None,
    ) -> ParameterTransitionsQueryResult:
        """Retrieve chronological change_log transitions excluding excluded reports."""
        _validate_date_range(start_date, end_date)
        _validate_limit(limit)

        param = self.repository.get_parameter(parameter_id)
        if param is None:
            return ParameterTransitionsQueryResult(
                parameter_id=parameter_id,
                transitions_available=False,
                limitations=[
                    f"Unknown parameter_id '{parameter_id}' in parameter_registry."
                ],
            )

        records = self.repository.get_filtered_change_log(
            user_id=user_id,
            parameter_id=parameter_id,
            start_date=start_date,
            end_date=end_date,
            include_excluded=False,
            limit=limit,
        )
        items = [
            TransitionItem(
                report_id=rec.report_id,
                previous_report_id=rec.previous_report_id,
                parameter_id=rec.parameter_id,
                label=rec.label,
                previous_status=rec.previous_status,
                current_status=rec.current_status,
                previous_value_canonical=rec.previous_value_canonical,
                current_value_canonical=rec.current_value_canonical,
                absolute_change=rec.absolute_change,
                percent_change=rec.percent_change,
                range_differs=rec.range_differs,
                created_at=rec.created_at,
            )
            for rec in records
        ]
        lims = (
            []
            if items
            else ["No active transitions found for this parameter in the selected window."]
        )
        return ParameterTransitionsQueryResult(
            parameter_id=param.parameter_id,
            parameter_name=param.canonical_name,
            transitions_available=bool(items),
            transitions=items,
            limitations=lims,
        )

    def get_latest_abnormal_parameters(
        self,
        user_id: str,
        as_of_date: datetime.date | None = None,
    ) -> LatestAbnormalQueryResult:
        """Return parameters whose latest eligible verified observation is HIGH or LOW."""
        parameter_ids = self.repository.get_user_test_ids(user_id)
        abnormal_items: list[AbnormalParameterItem] = []

        for pid in parameter_ids:
            param = self.repository.get_parameter(pid)
            pts = self.repository.query_parameter_history(
                user_id=user_id,
                parameter_id=pid,
                end_date=as_of_date,
                include_excluded=False,
                verified_only=True,
                limit=2,
            )
            if not pts:
                continue
            latest = pts[-1]
            if latest.status not in ABNORMAL_STATUSES:
                continue

            latest_obs = _to_observation(latest, param)
            prev_pt = pts[-2] if len(pts) >= 2 else None
            prev_obs = _to_observation(prev_pt, param) if prev_pt else None
            status_changed: bool | None = None
            if prev_pt is not None and are_results_comparable(prev_pt, latest):
                status_changed = prev_pt.status != latest.status

            abnormal_items.append(
                AbnormalParameterItem(
                    parameter_id=pid,
                    canonical_name=(
                        param.canonical_name if param else latest.canonical_name
                    ),
                    category=param.category if param else None,
                    canonical_unit=(
                        param.canonical_unit if param else latest.canonical_unit
                    ),
                    latest_value=latest.value,
                    latest_value_canonical=latest.value_canonical,
                    latest_unit=latest.unit_normalized or latest.unit,
                    status=latest.status,
                    ref_original_text=latest.ref_original_text,
                    report_id=latest.report_id,
                    report_date=latest.report_date,
                    lab_name=latest.lab_name,
                    previous_observation=prev_obs,
                    status_changed_from_previous=status_changed,
                    previous_status=prev_pt.status if prev_pt else None,
                    provenance=latest_obs.provenance,
                )
            )

        return LatestAbnormalQueryResult(
            as_of_date=as_of_date,
            abnormal_count=len(abnormal_items),
            items=abnormal_items,
        )

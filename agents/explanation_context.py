"""Python builder that assembles typed explanation context from stored memory."""

from agents.explanation_schemas import (
    ObservationContext,
    ProfileSummaryContext,
    ReportExplanationContext,
    TestExplanationContext,
    TransitionContext,
)
from database.models import HistoryPoint, TestProfile, TransitionRecord
from database.repository import ReportRepository
from services.test_catalog import CatalogEntry


def _to_observation_context(point: HistoryPoint) -> ObservationContext:
    """Convert a stored HistoryPoint into an ObservationContext."""
    return ObservationContext(
        report_id=point.report_id,
        report_date=point.report_date,
        lab_name=point.lab_name,
        original_name=point.original_name,
        value=point.value,
        value_canonical=point.value_canonical,
        unit=point.unit,
        unit_normalized=point.unit_normalized,
        ref_original_text=point.ref_original_text,
        ref_type=point.ref_type,
        ref_low_canonical=point.ref_low_canonical,
        ref_high_canonical=point.ref_high_canonical,
        ref_low_inclusive=point.ref_low_inclusive,
        ref_high_inclusive=point.ref_high_inclusive,
        status=point.status,
        lab_flag=point.lab_flag,
        is_lab_critical=point.is_lab_critical,
    )


def _to_profile_summary(profile: TestProfile | None) -> ProfileSummaryContext | None:
    """Convert a stored TestProfile into ProfileSummaryContext, or None."""
    if profile is None:
        return None
    return ProfileSummaryContext(
        times_seen=profile.times_seen,
        times_abnormal=profile.times_abnormal,
        baseline_value_canonical=profile.baseline_value_canonical,
        current_status=profile.current_status,
        streak_length=profile.streak_length,
        first_abnormal_date=profile.first_abnormal_date,
        last_abnormal_date=profile.last_abnormal_date,
        last_report_id=profile.last_report_id,
        watch_state=profile.watch_state,
    )


def _to_transition_contexts(
    transitions: list[TransitionRecord],
    history: list[HistoryPoint],
) -> list[TransitionContext]:
    """Pair precomputed transitions with their historical dates and ranges."""
    by_report_id = {point.report_id: point for point in history}
    contexts: list[TransitionContext] = []

    for item in transitions:
        previous_point = by_report_id.get(item.previous_report_id)
        current_point = by_report_id.get(item.report_id)
        if previous_point is None or current_point is None:
            continue
        contexts.append(
            TransitionContext(
                previous_report_id=item.previous_report_id,
                report_id=item.report_id,
                previous_date=previous_point.report_date,
                current_date=current_point.report_date,
                label=item.label,
                previous_status=item.previous_status,
                current_status=item.current_status,
                previous_value_canonical=item.previous_value_canonical,
                current_value_canonical=item.current_value_canonical,
                absolute_change=item.absolute_change,
                percent_change=item.percent_change,
                range_differs=item.range_differs,
                previous_ref_original_text=previous_point.ref_original_text,
                current_ref_original_text=current_point.ref_original_text,
            )
        )
    return contexts


def _resolve_display_name(
    test_id: str,
    history: list[HistoryPoint],
    catalog_by_id: dict[str, CatalogEntry],
) -> str:
    """Return the catalog canonical name when available, else the printed name."""
    entry = catalog_by_id.get(test_id)
    if entry is not None:
        return entry.canonical_name
    return history[-1].original_name


def _build_test_context(
    repository: ReportRepository,
    user_id: str,
    test_id: str,
    catalog_by_id: dict[str, CatalogEntry],
) -> TestExplanationContext | None:
    """Assemble explanation context for one test_id, or None if no verified history."""
    history = repository.get_user_test_history(user_id, test_id)
    if not history:
        return None

    profile = repository.get_test_profile(user_id, test_id)
    transitions = repository.get_change_log(user_id, test_id)
    observations = [_to_observation_context(point) for point in history]

    return TestExplanationContext(
        test_id=test_id,
        display_name=_resolve_display_name(test_id, history, catalog_by_id),
        observations=observations,
        transitions=_to_transition_contexts(transitions, history),
        profile=_to_profile_summary(profile),
    )


def _deduplicate_preserve_order(test_ids: list[str]) -> list[str]:
    """Return unique test_ids while preserving their first-seen order."""
    seen: set[str] = set()
    unique: list[str] = []
    for test_id in test_ids:
        if test_id not in seen:
            seen.add(test_id)
            unique.append(test_id)
    return unique


def build_explanation_context(
    repository: ReportRepository,
    user_id: str,
    test_ids: list[str] | None = None,
    catalog: list[CatalogEntry] | None = None,
) -> ReportExplanationContext:
    """Build the complete typed explanation context from stored longitudinal memory.

    Expects `rebuild_user_memory()` to have been run after any report
    ingestion, exclusion, or deletion; derived tables do not store a freshness
    watermark, so stale derived memory cannot be detected automatically here.
    """
    active_catalog = (
        catalog
        if catalog is not None
        else repository.get_active_catalog_entries(active_only=False)
    )
    catalog_by_id = {entry.test_id: entry for entry in active_catalog}
    raw_ids = (
        test_ids if test_ids is not None else repository.get_user_test_ids(user_id)
    )
    target_ids = _deduplicate_preserve_order(raw_ids)

    test_contexts: list[TestExplanationContext] = []
    for test_id in target_ids:
        context = _build_test_context(repository, user_id, test_id, catalog_by_id)
        if context is not None:
            test_contexts.append(context)

    return ReportExplanationContext(user_id=user_id, tests=test_contexts)

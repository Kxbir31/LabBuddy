"""Orchestration service for rebuilding derived longitudinal memory."""

import logging

from database.models import MutationPermit, TestProfile, TransitionRecord
from database.repository import ReportRepository
from memory.profile_builder import _filter_usable_history, build_test_profile
from memory.transition_engine import build_transition

logger = logging.getLogger(__name__)


def _build_transitions_for_history(
    history: list,
) -> list[TransitionRecord]:
    """Build transitions between each consecutive pair in chronological history."""
    transitions: list[TransitionRecord] = []
    for index in range(1, len(history)):
        transition = build_transition(history[index - 1], history[index])
        if transition is not None:
            transitions.append(transition)
    return transitions


def rebuild_user_memory(
    repository: ReportRepository,
    user_id: str,
    *,
    mutation_permit: MutationPermit | None = None,
) -> None:
    """Rebuild all derived profiles and transitions for user_id from episodic data."""
    histories = repository.get_all_user_test_histories(user_id)
    profiles: list[TestProfile] = []
    transitions: list[TransitionRecord] = []

    for test_id, history in histories.items():
        if not history or not _filter_usable_history(test_id, history):
            continue
        profiles.append(build_test_profile(user_id, test_id, history))
        transitions.extend(_build_transitions_for_history(history))

    repository.replace_derived_memory(
        user_id, profiles, transitions, mutation_permit=mutation_permit
    )
    logger.info(
        "Rebuilt longitudinal memory for user=%s: %d profile(s), %d transition(s).",
        user_id,
        len(profiles),
        len(transitions),
    )

"""End-to-end explanation service: context -> pipeline -> atomic persistence."""

import hashlib

from pydantic import BaseModel

from agents.explanation_context import build_explanation_context
from agents.explanation_pipeline import (
    ExplanationPipelineResult,
    GenerationSource,
    run_explanation_pipeline,
)
from agents.explanation_schemas import ReportExplanationContext, TestExplanationContext
from agents.narrative_validation_schemas import ValidationStatus
from config.settings import Settings, get_settings
from database.models import (
    ExplanationNoteCreate,
    MutationPermit,
    StoredExplanationNote,
)
from database.repository import ReportRepository
from memory.memory_service import rebuild_user_memory

SCHEMA_VERSION = "1.0"


class PersistedExplanationOutcome(BaseModel):
    """Combined result of running the explanation pipeline and persisting notes."""

    pipeline_result: ExplanationPipelineResult
    saved_note_ids: list[int]
    context: ReportExplanationContext


def compute_test_context_fingerprint(test_ctx: TestExplanationContext) -> str:
    """Compute a deterministic SHA-256 fingerprint of a TestExplanationContext."""
    return hashlib.sha256(test_ctx.model_dump_json().encode("utf-8")).hexdigest()


def _validation_status_for_result(result: ExplanationPipelineResult) -> str:
    """Determine the final validation status label for persistence."""
    if result.source == GenerationSource.DETERMINISTIC_FALLBACK:
        return ValidationStatus.VALID.value
    if result.source == GenerationSource.RETRY_GENERATION and result.retry_validation:
        return result.retry_validation.status.value
    if result.initial_validation is not None:
        return result.initial_validation.status.value
    return ValidationStatus.VALID.value


def _build_note_creates(
    context: ReportExplanationContext,
    result: ExplanationPipelineResult,
    settings: Settings,
) -> list[ExplanationNoteCreate]:
    """Map accepted pipeline findings into ExplanationNoteCreate payloads."""
    test_by_id = {t.test_id: t for t in context.tests}
    validation_status = _validation_status_for_result(result)
    model_name = (
        "deterministic_fallback"
        if result.source == GenerationSource.DETERMINISTIC_FALLBACK
        else settings.model_name
    )

    notes: list[ExplanationNoteCreate] = []
    for finding in result.response.findings:
        test_ctx = test_by_id[finding.test_id]
        test_warnings = [
            w.model_dump(mode="json")
            for w in result.warnings
            if w.test_id == finding.test_id
        ]
        notes.append(
            ExplanationNoteCreate(
                report_id=test_ctx.observations[-1].report_id,
                user_id=context.user_id,
                test_id=finding.test_id,
                narrative=finding.narrative,
                source=result.source.value,
                retried=result.retried,
                validation_status=validation_status,
                warnings=test_warnings,
                report_ids=[obs.report_id for obs in test_ctx.observations],
                context_fingerprint=compute_test_context_fingerprint(test_ctx),
                error_category=result.error_category.value
                if result.error_category
                else None,
                model_name=model_name,
                schema_version=SCHEMA_VERSION,
            )
        )
    return notes


def generate_and_persist_explanation(
    repository: ReportRepository,
    user_id: str,
    test_ids: list[str] | None = None,
    settings: Settings | None = None,
    rebuild_memory: bool = True,
    mutation_permit: MutationPermit | None = None,
) -> PersistedExplanationOutcome:
    """Rebuild derived memory if enabled, run explanation pipeline, and persist notes."""
    if rebuild_memory:
        rebuild_user_memory(repository, user_id, mutation_permit=mutation_permit)
    active_settings = settings or get_settings()
    context = build_explanation_context(repository, user_id, test_ids=test_ids)
    result = run_explanation_pipeline(context, settings=active_settings)
    if mutation_permit is not None:
        repository.heartbeat_mutation_permit(mutation_permit)
    notes = _build_note_creates(context, result, active_settings)
    saved_ids = repository.save_explanation_notes(
        user_id, notes, mutation_permit=mutation_permit
    )
    return PersistedExplanationOutcome(
        pipeline_result=result,
        saved_note_ids=saved_ids,
        context=context,
    )


def is_explanation_stale(
    repository: ReportRepository,
    note: StoredExplanationNote,
    current_test_ctx: TestExplanationContext | None = None,
) -> bool:
    """Return True if reports were excluded/deleted or the test context changed."""
    if not repository.are_report_ids_active(note.user_id, note.report_ids):
        return True

    if current_test_ctx is None:
        fresh_context = build_explanation_context(
            repository, note.user_id, test_ids=[note.test_id]
        )
        if not fresh_context.tests:
            return True
        current_test_ctx = fresh_context.tests[0]

    return (
        compute_test_context_fingerprint(current_test_ctx) != note.context_fingerprint
    )

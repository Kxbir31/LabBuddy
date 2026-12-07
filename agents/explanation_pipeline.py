"""Application-level explanation pipeline with 1-retry and deterministic fallback."""

import logging
from enum import StrEnum

from pydantic import BaseModel, Field, ValidationError

from agents.explanation_agent import (
    EmptyExplanationContextError,
    ExplanationApiError,
    InvalidExplanationResponseError,
    generate_explanation,
)
from agents.explanation_schemas import (
    ExplanationFinding,
    ExplanationResponse,
    ReportExplanationContext,
    TestExplanationContext,
)
from agents.narrative_claim_validator import validate_explanation_claims
from agents.narrative_validation_schemas import (
    IssueSeverity,
    NarrativeValidationResult,
    ValidationIssue,
)
from config.settings import Settings
from services.result_schemas import RangeType

logger = logging.getLogger(__name__)


class GenerationSource(StrEnum):
    """Origin of the final validated explanation returned by the pipeline."""

    INITIAL_GENERATION = "INITIAL_GENERATION"
    RETRY_GENERATION = "RETRY_GENERATION"
    DETERMINISTIC_FALLBACK = "DETERMINISTIC_FALLBACK"


class PipelineErrorCategory(StrEnum):
    """Structured diagnostic category when generation or validation fails."""

    INITIAL_GENERATION_FAILED = "initial_generation_failed"
    INITIAL_VALIDATION_FAILED = "initial_validation_failed"
    RETRY_GENERATION_FAILED = "retry_generation_failed"
    RETRY_VALIDATION_FAILED = "retry_validation_failed"


class FallbackConstructionError(Exception):
    """Raised if deterministic fallback construction itself fails."""


class ExplanationPipelineResult(BaseModel):
    """Structured pipeline output identifying narrative source and diagnostics."""

    response: ExplanationResponse
    source: GenerationSource
    retried: bool
    initial_validation: NarrativeValidationResult | None = None
    retry_validation: NarrativeValidationResult | None = None
    warnings: list[ValidationIssue] = Field(default_factory=list)
    error_category: PipelineErrorCategory | None = None


def _collect_warnings(validation: NarrativeValidationResult) -> list[ValidationIssue]:
    """Return all WARN issues from a validation result."""
    return [i for i in validation.issues if i.severity == IssueSeverity.WARN]


def _format_value_and_unit(value: float | None, unit: str) -> str:
    """Format a measured value and unit without inventing missing values."""
    if value is None:
        return "not a numeric measurement"
    formatted = f"{value:g}"
    return f"{formatted} {unit}".strip()


def _build_test_fallback_narrative(test_ctx: TestExplanationContext) -> str:
    """Build a neutral, strictly factual narrative for one test from stored facts."""
    lines: list[str] = [f"{test_ctx.display_name}:"]
    if test_ctx.observations:
        latest = test_ctx.observations[-1]
        val_text = _format_value_and_unit(latest.value, latest.unit)
        lines.append(
            f"- Latest recorded result ({latest.report_date.isoformat()}): {val_text}."
        )
        if latest.ref_type != RangeType.MISSING and latest.ref_original_text.strip():
            lines.append(f"- Reference range: {latest.ref_original_text}.")
        else:
            lines.append("- Reference range: not available.")
        lines.append(f"- Stored status: {latest.status.value}.")
    else:
        lines.append("- No verified observations available.")

    if test_ctx.transitions:
        tr = test_ctx.transitions[-1]
        lines.append(
            f"- Latest transition ({tr.previous_date.isoformat()} to "
            f"{tr.current_date.isoformat()}): {tr.label}."
        )
        if tr.absolute_change is not None:
            lines.append(f"- Absolute change: {tr.absolute_change:+g}.")
        if tr.percent_change is not None:
            lines.append(f"- Percentage change: {tr.percent_change:+.1f}%.")
        if any(item.range_differs for item in test_ctx.transitions):
            lines.append("- Historical reference ranges differed between observations.")

    if test_ctx.profile is not None:
        lines.append(
            f"- History summary: seen {test_ctx.profile.times_seen} time(s), "
            f"abnormal {test_ctx.profile.times_abnormal} time(s), "
            f"current streak {test_ctx.profile.streak_length}."
        )
    return "\n".join(lines)


def build_deterministic_fallback(
    context: ReportExplanationContext,
) -> ExplanationResponse:
    """Generate a strictly factual Python fallback response without any LLM."""
    if not context.tests:
        raise EmptyExplanationContextError(
            "Cannot build fallback explanation for an empty ReportExplanationContext."
        )
    try:
        findings = [
            ExplanationFinding(
                test_id=test_ctx.test_id,
                narrative=_build_test_fallback_narrative(test_ctx),
            )
            for test_ctx in context.tests
        ]
        return ExplanationResponse(findings=findings)
    except (TypeError, ValueError, ValidationError) as exc:
        raise FallbackConstructionError(
            f"Failed to construct deterministic fallback: {exc}"
        ) from exc


def _fallback_result(
    context: ReportExplanationContext,
    retried: bool,
    error_category: PipelineErrorCategory,
    initial_validation: NarrativeValidationResult | None = None,
    retry_validation: NarrativeValidationResult | None = None,
) -> ExplanationPipelineResult:
    """Build a deterministic fallback ExplanationPipelineResult."""
    fallback_response = build_deterministic_fallback(context)
    return ExplanationPipelineResult(
        response=fallback_response,
        source=GenerationSource.DETERMINISTIC_FALLBACK,
        retried=retried,
        initial_validation=initial_validation,
        retry_validation=retry_validation,
        warnings=[],
        error_category=error_category,
    )


def run_explanation_pipeline(
    context: ReportExplanationContext,
    settings: Settings | None = None,
) -> ExplanationPipelineResult:
    """Generate, validate, optionally retry once, or fall back deterministically."""
    if not context.tests:
        raise EmptyExplanationContextError(
            "Cannot run explanation pipeline on an empty ReportExplanationContext."
        )

    try:
        initial_response = generate_explanation(context, settings=settings)
    except (ExplanationApiError, InvalidExplanationResponseError) as exc:
        logger.warning("Initial explanation generation failed: %s", type(exc).__name__)
        return _fallback_result(
            context,
            retried=False,
            error_category=PipelineErrorCategory.INITIAL_GENERATION_FAILED,
        )

    try:
        initial_validation = validate_explanation_claims(initial_response, context)
    except (ValueError, ValidationError) as exc:
        logger.warning("Initial explanation validation errored: %s", type(exc).__name__)
        return _fallback_result(
            context,
            retried=False,
            error_category=PipelineErrorCategory.INITIAL_VALIDATION_FAILED,
        )

    if initial_validation.is_valid:
        return ExplanationPipelineResult(
            response=initial_response,
            source=GenerationSource.INITIAL_GENERATION,
            retried=False,
            initial_validation=initial_validation,
            warnings=_collect_warnings(initial_validation),
        )

    logger.info(
        "Initial explanation failed validation; running single corrective retry."
    )
    try:
        retry_response = generate_explanation(
            context,
            settings=settings,
            corrective_feedback=initial_validation.retry_feedback,
        )
    except (ExplanationApiError, InvalidExplanationResponseError) as exc:
        logger.warning("Retry explanation generation failed: %s", type(exc).__name__)
        return _fallback_result(
            context,
            retried=True,
            error_category=PipelineErrorCategory.RETRY_GENERATION_FAILED,
            initial_validation=initial_validation,
        )

    try:
        retry_validation = validate_explanation_claims(retry_response, context)
    except (ValueError, ValidationError) as exc:
        logger.warning("Retry explanation validation errored: %s", type(exc).__name__)
        return _fallback_result(
            context,
            retried=True,
            error_category=PipelineErrorCategory.RETRY_VALIDATION_FAILED,
            initial_validation=initial_validation,
        )

    if retry_validation.is_valid:
        return ExplanationPipelineResult(
            response=retry_response,
            source=GenerationSource.RETRY_GENERATION,
            retried=True,
            initial_validation=initial_validation,
            retry_validation=retry_validation,
            warnings=_collect_warnings(retry_validation),
        )

    logger.warning("Retry explanation failed validation; using deterministic fallback.")
    return _fallback_result(
        context,
        retried=True,
        error_category=PipelineErrorCategory.RETRY_VALIDATION_FAILED,
        initial_validation=initial_validation,
        retry_validation=retry_validation,
    )

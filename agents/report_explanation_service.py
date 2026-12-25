"""Report-level AI explanation service reusing Phase 5 ADK, validation, and fallback."""

import hashlib
import json

from pydantic import BaseModel

from agents.explanation_context import build_explanation_context
from agents.explanation_pipeline import (
    ExplanationPipelineResult,
    GenerationSource,
    run_explanation_pipeline,
)
from agents.explanation_schemas import (
    AbnormalFindingExplanation,
    CurrentReportFindingContext,
    HistoricalComparisonSummary,
    ReportAnalysisContext,
    ReportExplanationContext,
    ReportExplanationResponse,
)
from agents.explanation_service import compute_test_context_fingerprint
from agents.medical_knowledge import get_medical_knowledge, missing_knowledge_notice
from config.settings import Settings, get_settings
from database.models import (
    MutationPermit,
    ReportExplanationCreate,
    StoredReport,
    StoredReportExplanation,
)
from database.repository import ReportRepository
from memory.memory_service import rebuild_user_memory
from services.errors import ReportNotFoundError
from services.result_schemas import ResultStatus

REPORT_MEDICAL_DISCLAIMER = (
    "This explanation is for informational purposes only and is not a medical "
    "diagnosis, treatment recommendation, or substitute for professional medical advice."
)


class EmptyReportContextError(ValueError):
    """Raised when a report has no verified mapped laboratory results to analyze."""


class ExcludedReportError(ValueError):
    """Raised when explanation generation is requested for an excluded report."""


class StructuredReportValidationError(ValueError):
    """Raised when a structured ReportExplanationResponse contradicts verified facts."""


class PersistedReportExplanationOutcome(BaseModel):
    """Result of generating, validating, and persisting a report-level explanation."""

    pipeline_result: ExplanationPipelineResult
    structured_response: ReportExplanationResponse
    stored_note: StoredReportExplanation
    context: ReportAnalysisContext


def _resolve_report_label(
    repository: ReportRepository, user_id: str, report_id: int
) -> tuple[StoredReport, str]:
    report = repository.get_report(report_id)
    if report.user_id != user_id:
        raise ReportNotFoundError(f"Report #{report_id} not found.")
    all_reports = repository.list_reports(user_id)
    label = next(
        (
            f"Lab Report {idx}"
            for idx, r in enumerate(all_reports, start=1)
            if r.id == report_id
        ),
        f"Lab Report #{report_id}",
    )
    return report, label


def build_report_analysis_context(
    repository: ReportRepository,
    user_id: str,
    report_id: int,
) -> ReportAnalysisContext:
    """Build complete report-level context from verified report results and longitudinal memory."""
    report, label = _resolve_report_label(repository, user_id, report_id)
    if report.is_excluded:
        raise ExcludedReportError(
            "Cannot generate analysis for an excluded report. Include it first."
        )

    verified_results = repository.get_verified_results_for_report(
        user_id, report_id, include_excluded=False
    )
    current_findings: list[CurrentReportFindingContext] = []
    report_test_ids: list[str] = []
    seen_test_ids: set[str] = set()

    for res in verified_results:
        if res.test_id is None:
            continue
        current_findings.append(
            CurrentReportFindingContext(
                test_id=res.test_id,
                test_name=res.canonical_name or res.original_name,
                measured_value=res.value,
                normalized_value=res.value_canonical,
                unit=res.unit,
                normalized_unit=res.unit_normalized,
                reference_range=res.ref_original_text or "",
                result_status=res.status,
                lab_flag=res.lab_flag,
                parse_status=res.parse_status.value,
            )
        )
        if res.test_id not in seen_test_ids:
            seen_test_ids.add(res.test_id)
            report_test_ids.append(res.test_id)

    if not report_test_ids:
        raise EmptyReportContextError(
            "This report has no verified mapped laboratory tests to analyze."
        )

    history_bundle = build_explanation_context(
        repository, user_id, test_ids=report_test_ids
    )
    return ReportAnalysisContext(
        user_id=user_id,
        report_id=report.id,
        report_label=label,
        report_date=report.report_date,
        lab_name=report.lab_name,
        file_name=report.file_name,
        current_findings=current_findings,
        test_contexts=history_bundle.tests,
    )


def compute_report_context_fingerprint(context: ReportAnalysisContext) -> str:
    """Compute a deterministic SHA-256 fingerprint for report-level staleness detection."""
    payload = {
        "report_id": context.report_id,
        "report_date": context.report_date.isoformat(),
        "current_findings": [
            f.model_dump(mode="json") for f in context.current_findings
        ],
        "tests": [
            {
                "test_id": tc.test_id,
                "fp": compute_test_context_fingerprint(tc),
            }
            for tc in context.test_contexts
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def is_report_explanation_stale(
    repository: ReportRepository,
    note: StoredReportExplanation,
    current_ctx: ReportAnalysisContext | None = None,
) -> bool:
    """Return True if referenced reports are excluded/deleted or report context changed."""
    if not repository.are_report_ids_active(note.user_id, note.report_ids):
        return True
    try:
        active_ctx = (
            current_ctx
            if current_ctx is not None
            else build_report_analysis_context(repository, note.user_id, note.report_id)
        )
    except (ReportNotFoundError, ExcludedReportError, EmptyReportContextError):
        return True
    return compute_report_context_fingerprint(active_ctx) != note.context_fingerprint


def _build_structured_report_response(
    context: ReportAnalysisContext,
    pipeline_result: ExplanationPipelineResult,
) -> ReportExplanationResponse:
    narratives = {f.test_id: f.narrative for f in pipeline_result.response.findings}
    highs = [
        f for f in context.current_findings if f.result_status == ResultStatus.HIGH
    ]
    lows = [f for f in context.current_findings if f.result_status == ResultStatus.LOW]
    normals = [
        f for f in context.current_findings if f.result_status == ResultStatus.NORMAL
    ]
    others = [
        f
        for f in context.current_findings
        if f.result_status
        not in {ResultStatus.HIGH, ResultStatus.LOW, ResultStatus.NORMAL}
    ]

    is_fallback = pipeline_result.source == GenerationSource.DETERMINISTIC_FALLBACK
    abnormal_findings: list[AbnormalFindingExplanation] = []
    missing_knowledge_notes: list[str] = []
    related_notes: list[str] = []
    normal_names = {f.test_name for f in normals}

    for f in highs + lows:
        base_narrative = narratives.get(
            f.test_id,
            f"{f.test_name} was {f.measured_value} {f.unit} ({f.result_status.value}).",
        )
        kb = get_medical_knowledge(f.test_id)
        if kb is None:
            missing_knowledge_notes.append(missing_knowledge_notice(f.test_name))
            what_it_measures = (
                f"{f.test_name} is a laboratory measurement reported in {f.unit}."
            )
            what_result_means = (
                f"Your measured value of {f.measured_value} {f.unit} is "
                f"{f.result_status.value} relative to the printed reference range "
                f"({f.reference_range or 'Not provided'})."
            )
            possible_indications: list[str] = []
            precautions = [
                "Do not start or stop prescribed medications or supplements without medical advice.",
                "Bring this report and any prior laboratory reports to your appointment.",
            ]
            when_to_seek_care = (
                "Detailed AI interpretation could not be generated; please review this verified result with a qualified clinician."
                if is_fallback
                else "Schedule a routine or prompt medical consultation to interpret this result alongside your symptoms and medical history."
            )
            questions = [
                f"What are the possible reasons for this {f.result_status.value} {f.test_name} result?",
                "Should this test be repeated or compared with previous reports?",
            ]
        else:
            what_it_measures = f"{kb.what_it_measures} {kb.physiological_role}"
            meaning_detail = (
                kb.high_meaning
                if f.result_status == ResultStatus.HIGH
                else kb.low_meaning
            )
            what_result_means = (
                f"Your measured value of {f.measured_value} {f.unit} is "
                f"{'above' if f.result_status == ResultStatus.HIGH else 'below'} "
                f"the printed reference range ({f.reference_range or 'Not provided'}). "
                f"{meaning_detail}"
            )
            possible_indications = list(
                kb.common_high_explanations
                if f.result_status == ResultStatus.HIGH
                else kb.common_low_explanations
            )
            precautions = [
                kb.precautionary_guidance,
                "Bring this report and any prior laboratory reports to your appointment.",
            ]
            when_to_seek_care = kb.when_to_seek_care
            questions = list(kb.doctor_questions)
            present_normal_related = [
                name for name in kb.related_tests if name in normal_names
            ]
            if present_normal_related:
                related_notes.append(
                    f"Related tests in this report ({', '.join(present_normal_related)}) "
                    f"were within their printed reference ranges, which clinicians consider alongside {f.test_name}."
                )

        abnormal_findings.append(
            AbnormalFindingExplanation(
                test_id=f.test_id,
                test_name=f.test_name,
                measured_value=f.measured_value,
                unit=f.unit,
                reference_range=f.reference_range or "Not provided",
                observed_status=f.result_status,
                report_date=context.report_date,
                explanation=base_narrative,
                what_it_measures=what_it_measures,
                what_result_means=what_result_means,
                possible_indications=possible_indications,
                precautions_before_doctor=precautions,
                when_to_seek_care=when_to_seek_care,
                questions_for_doctor=questions,
            )
        )

    normal_summary = (
        f"{len(normals)} measurement(s) were within their printed reference ranges: "
        + ", ".join(f.test_name for f in normals)
        + "."
        if normals
        else "No NORMAL results were recorded in this report."
    )

    historical_comparisons: list[HistoricalComparisonSummary] = []
    for tc in context.test_contexts:
        if tc.transitions:
            obs_by_rep = {o.report_id: o for o in tc.observations}
            tr = tc.transitions[-1]
            prev_obs = obs_by_rep.get(tr.previous_report_id)
            curr_obs = obs_by_rep.get(tr.report_id)
            if prev_obs is not None and curr_obs is not None:
                direction = "unchanged"
                if tr.absolute_change is not None:
                    if tr.absolute_change > 0:
                        direction = "increased"
                    elif tr.absolute_change < 0:
                        direction = "decreased"
                historical_comparisons.append(
                    HistoricalComparisonSummary(
                        test_id=tc.test_id,
                        test_name=tc.display_name,
                        previous_value=tr.previous_value_canonical,
                        current_value=tr.current_value_canonical,
                        previous_date=prev_obs.report_date,
                        current_date=curr_obs.report_date,
                        unit=curr_obs.unit_normalized or curr_obs.unit,
                        direction_of_change=direction,
                        comparable=not tr.range_differs,
                    )
                )

    missing_info: list[str] = []
    for f in context.current_findings:
        if not f.reference_range:
            missing_info.append(f"{f.test_name}: reference range not provided.")
        if f.result_status == ResultStatus.UNKNOWN:
            missing_info.append(
                f"{f.test_name}: status is UNKNOWN and not assumed normal."
            )

    active_val = pipeline_result.retry_validation or pipeline_result.initial_validation
    warning_msgs = [
        issue.message for issue in (active_val.issues if active_val else [])
    ]

    patient_limitations: list[str] = list(missing_info) + missing_knowledge_notes
    if is_fallback:
        patient_limitations.append(
            "Automated AI narrative validation fell back to deterministic mode; showing verified laboratory facts and curated educational reference information only."
        )
    if not historical_comparisons:
        patient_limitations.append(
            "No prior reports are available for longitudinal comparison."
        )

    discussion_points = (
        [
            f"Discuss {ab.test_name} ({ab.measured_value} {ab.unit}, {ab.observed_status.value}) and whether repeat testing is needed."
            for ab in abnormal_findings
        ]
        if abnormal_findings
        else ["Review overall report findings with your clinician during routine follow-up."]
    )

    return ReportExplanationResponse(
        overall_summary=(
            f"{context.report_label} ({context.report_date.isoformat()}) contains "
            f"{len(context.current_findings)} verified test result(s): "
            f"{len(highs)} HIGH, {len(lows)} LOW, {len(normals)} NORMAL, and "
            f"{len(others)} other/unknown."
        ),
        abnormal_findings=abnormal_findings,
        normal_findings_summary=normal_summary,
        historical_comparisons=historical_comparisons,
        important_observations=(
            "Findings reflect verified laboratory measurements only. "
            "No causal or diagnostic relationships are inferred beyond the supplied data."
        ),
        related_findings_note=(
            " ".join(related_notes)
            if related_notes
            else (
                "Multiple abnormal findings do not by themselves establish a shared cause or diagnosis."
                if len(abnormal_findings) > 1
                else ""
            )
        ),
        missing_information=missing_info,
        doctor_discussion_points=discussion_points,
        patient_limitations=patient_limitations,
        conclusion=(
            "Detailed AI interpretation could not be generated; showing verified laboratory facts only."
            if is_fallback
            else (
                f"Report analysis completed using {pipeline_result.source.value}. "
                "Please review abnormal or changing results with a qualified clinician."
            )
        ),
        warnings=warning_msgs,
        disclaimer=REPORT_MEDICAL_DISCLAIMER,
    )


def format_report_summary_text(
    context: ReportAnalysisContext,
    structured: ReportExplanationResponse,
) -> str:
    """Format a structured ReportExplanationResponse into readable sectioned text."""
    lines = [
        f"{context.report_label} – Comprehensive Analysis ({context.report_date.isoformat()})",
        "",
        "A. Overall Summary",
        structured.overall_summary,
        "",
        "B. Abnormal Findings",
    ]
    if not structured.abnormal_findings:
        lines.append("No HIGH or LOW laboratory results were observed in this report.")
    else:
        for ab in structured.abnormal_findings:
            lines.append(
                f"- {ab.test_name}: {ab.measured_value} {ab.unit} "
                f"(Reference: {ab.reference_range}) — {ab.observed_status.value}. {ab.explanation}"
            )
            if ab.what_it_measures:
                lines.append(f"  What it measures: {ab.what_it_measures}")
            if ab.what_result_means:
                lines.append(f"  What this result means: {ab.what_result_means}")
            if ab.possible_indications:
                lines.append(
                    "  Common general explanations: "
                    + "; ".join(ab.possible_indications)
                )
            if ab.precautions_before_doctor:
                lines.append(
                    "  Before seeing your doctor: "
                    + " ".join(ab.precautions_before_doctor)
                )
            if ab.when_to_seek_care:
                lines.append(f"  When to seek care: {ab.when_to_seek_care}")
            if ab.questions_for_doctor:
                lines.append(
                    "  Questions for your doctor: "
                    + " | ".join(ab.questions_for_doctor)
                )

    lines.extend(
        [
            "",
            "C. Normal Findings",
            structured.normal_findings_summary,
            "",
            "D. Historical Comparison",
        ]
    )
    if not structured.historical_comparisons:
        lines.append(
            "No prior comparable historical measurements were available for tests in this report."
        )
    else:
        for hc in structured.historical_comparisons:
            lines.append(
                f"- {hc.test_name}: previous {hc.previous_value} {hc.unit or ''} ({hc.previous_date.isoformat()}) -> "
                f"latest {hc.current_value} {hc.unit or ''} ({hc.current_date.isoformat()}), "
                f"direction={hc.direction_of_change}, comparable={hc.comparable}."
            )

    lines.extend(
        [
            "",
            "E. Important Observations & Missing/Uncertain Data",
            structured.important_observations,
        ]
    )
    if structured.related_findings_note:
        lines.append(structured.related_findings_note)
    for item in structured.patient_limitations:
        lines.append(f"- {item}")

    if structured.doctor_discussion_points:
        lines.extend(["", "F. Suggested Doctor-Discussion Points"])
        for pt in structured.doctor_discussion_points:
            lines.append(f"- {pt}")

    lines.extend(
        [
            "",
            "G. Conclusion",
            structured.conclusion,
            "",
            "H. Medical Disclaimer",
            structured.disclaimer,
        ]
    )
    return "\n".join(lines)


def validate_structured_report_response(
    response: ReportExplanationResponse,
    context: ReportAnalysisContext,
) -> None:
    """Independently verify every structured abnormal finding and historical comparison."""
    findings_by_id = {f.test_id: f for f in context.current_findings}
    contexts_by_id = {tc.test_id: tc for tc in context.test_contexts}

    for ab in response.abnormal_findings:
        expected = findings_by_id.get(ab.test_id)
        if expected is None:
            raise StructuredReportValidationError(
                f"Unknown test_id in abnormal_findings: {ab.test_id}"
            )
        if expected.result_status not in {ResultStatus.HIGH, ResultStatus.LOW}:
            raise StructuredReportValidationError(
                f"Test {ab.test_id} is {expected.result_status.value}, not abnormal."
            )
        if ab.measured_value != expected.measured_value:
            raise StructuredReportValidationError(
                f"Measured value mismatch for {ab.test_id}: {ab.measured_value} != {expected.measured_value}"
            )
        if ab.unit != expected.unit:
            raise StructuredReportValidationError(
                f"Unit mismatch for {ab.test_id}: {ab.unit!r} != {expected.unit!r}"
            )
        expected_range = expected.reference_range or "Not provided"
        if ab.reference_range != expected_range:
            raise StructuredReportValidationError(
                f"Reference range mismatch for {ab.test_id}: {ab.reference_range!r} != {expected_range!r}"
            )
        if ab.observed_status != expected.result_status:
            raise StructuredReportValidationError(
                f"Status mismatch for {ab.test_id}: {ab.observed_status.value} != {expected.result_status.value}"
            )

    for hc in response.historical_comparisons:
        tc = contexts_by_id.get(hc.test_id)
        if tc is None or not tc.transitions:
            raise StructuredReportValidationError(
                f"Historical comparison for {hc.test_id} has no verified transitions."
            )
        tr = tc.transitions[-1]
        obs_by_rep = {o.report_id: o for o in tc.observations}
        prev_obs = obs_by_rep.get(tr.previous_report_id)
        curr_obs = obs_by_rep.get(tr.report_id)
        if prev_obs is None or curr_obs is None:
            raise StructuredReportValidationError(
                f"Historical comparison for {hc.test_id} lacks matching observations."
            )
        if (
            hc.previous_value != tr.previous_value_canonical
            or hc.current_value != tr.current_value_canonical
            or hc.previous_date != prev_obs.report_date
            or hc.current_date != curr_obs.report_date
        ):
            raise StructuredReportValidationError(
                f"Historical comparison values/dates mismatch for {hc.test_id}."
            )


def generate_report_explanation(
    repository: ReportRepository,
    user_id: str,
    report_id: int,
    settings: Settings | None = None,
    rebuild_memory: bool = True,
    mutation_permit: MutationPermit | None = None,
) -> PersistedReportExplanationOutcome:
    """Build report context, run Phase 5 ADK + validation pipeline, and persist report note."""
    if rebuild_memory:
        rebuild_user_memory(repository, user_id, mutation_permit=mutation_permit)

    active_settings = settings or get_settings()
    context = build_report_analysis_context(repository, user_id, report_id)
    pipeline_input = ReportExplanationContext(
        user_id=user_id, tests=context.test_contexts
    )
    pipeline_result = run_explanation_pipeline(pipeline_input, settings=active_settings)
    if mutation_permit is not None:
        repository.heartbeat_mutation_permit(mutation_permit)
    structured = _build_structured_report_response(context, pipeline_result)
    validate_structured_report_response(structured, context)
    summary_text = format_report_summary_text(context, structured)

    active_val = pipeline_result.retry_validation or pipeline_result.initial_validation
    validation_status = active_val.status.value if active_val is not None else "VALID"
    warnings_dicts: list[dict[str, object]] = [
        {
            "test_id": issue.test_id,
            "severity": issue.severity.value,
            "category": issue.category,
            "message": issue.message,
        }
        for issue in (active_val.issues if active_val is not None else [])
    ]
    findings_dicts: list[dict[str, object]] = [
        {"test_id": f.test_id, "narrative": f.narrative}
        for f in pipeline_result.response.findings
    ]
    referenced_report_ids = sorted(
        {
            report_id,
            *(obs.report_id for tc in context.test_contexts for obs in tc.observations),
        }
    )
    fingerprint = compute_report_context_fingerprint(context)

    note_id = repository.save_report_explanation(
        user_id,
        ReportExplanationCreate(
            report_id=report_id,
            user_id=user_id,
            report_label=context.report_label,
            summary_text=summary_text,
            source=pipeline_result.source.value,
            retried=pipeline_result.retried,
            validation_status=validation_status,
            warnings=warnings_dicts,
            findings=findings_dicts,
            report_ids=referenced_report_ids,
            context_fingerprint=fingerprint,
            model_name=active_settings.model_name,
        ),
        mutation_permit=mutation_permit,
    )
    stored = repository.get_report_explanation(user_id, note_id)
    assert stored is not None
    return PersistedReportExplanationOutcome(
        pipeline_result=pipeline_result,
        structured_response=structured,
        stored_note=stored,
        context=context,
    )

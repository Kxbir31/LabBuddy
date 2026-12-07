"""Report-level AI explanation service reusing Phase 5 ADK, validation, and fallback."""

import hashlib
import json

from pydantic import BaseModel

from agents.explanation_context import build_explanation_context
from agents.explanation_pipeline import (
    ExplanationPipelineResult,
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
from config.settings import Settings, get_settings
from database.models import (
    ReportExplanationCreate,
    StoredReport,
    StoredReportExplanation,
    StoredResult,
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
        (f"Lab Report {idx}" for idx, r in enumerate(all_reports, start=1) if r.id == report_id),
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
    highs = [f for f in context.current_findings if f.result_status == ResultStatus.HIGH]
    lows = [f for f in context.current_findings if f.result_status == ResultStatus.LOW]
    normals = [f for f in context.current_findings if f.result_status == ResultStatus.NORMAL]
    others = [
        f
        for f in context.current_findings
        if f.result_status not in {ResultStatus.HIGH, ResultStatus.LOW, ResultStatus.NORMAL}
    ]

    abnormal_findings = [
        AbnormalFindingExplanation(
            test_id=f.test_id,
            test_name=f.test_name,
            measured_value=f.measured_value,
            unit=f.unit,
            reference_range=f.reference_range or "Not provided",
            observed_status=f.result_status,
            explanation=narratives.get(
                f.test_id,
                f"{f.test_name} was {f.measured_value} {f.unit} ({f.result_status.value}).",
            ),
        )
        for f in highs + lows
    ]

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
            missing_info.append(f"{f.test_name}: status is UNKNOWN and not assumed normal.")

    active_val = pipeline_result.retry_validation or pipeline_result.initial_validation
    warning_msgs = [issue.message for issue in (active_val.issues if active_val else [])]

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
        missing_information=missing_info,
        conclusion=(
            f"Report analysis completed using {pipeline_result.source.value}. "
            "Please review abnormal or changing results with a qualified clinician."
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

    lines.extend(["", "C. Normal Findings", structured.normal_findings_summary, "", "D. Historical Comparison"])
    if not structured.historical_comparisons:
        lines.append("No prior comparable historical measurements were available for tests in this report.")
    else:
        for hc in structured.historical_comparisons:
            lines.append(
                f"- {hc.test_name}: previous {hc.previous_value} {hc.unit or ''} ({hc.previous_date.isoformat()}) -> "
                f"latest {hc.current_value} {hc.unit or ''} ({hc.current_date.isoformat()}), "
                f"direction={hc.direction_of_change}, comparable={hc.comparable}."
            )

    lines.extend(["", "E. Important Observations & Missing/Uncertain Data", structured.important_observations])
    for item in structured.missing_information:
        lines.append(f"- {item}")

    lines.extend(["", "F. Conclusion", structured.conclusion, "", "G. Medical Disclaimer", structured.disclaimer])
    return "\n".join(lines)


def generate_report_explanation(
    repository: ReportRepository,
    user_id: str,
    report_id: int,
    settings: Settings | None = None,
    rebuild_memory: bool = True,
) -> PersistedReportExplanationOutcome:
    """Build report context, run Phase 5 ADK + validation pipeline, and persist report note."""
    if rebuild_memory:
        rebuild_user_memory(repository, user_id)

    active_settings = settings or get_settings()
    context = build_report_analysis_context(repository, user_id, report_id)
    pipeline_input = ReportExplanationContext(
        user_id=user_id, tests=context.test_contexts
    )
    pipeline_result = run_explanation_pipeline(pipeline_input, settings=active_settings)
    structured = _build_structured_report_response(context, pipeline_result)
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
    )
    stored = repository.get_report_explanation(user_id, note_id)
    assert stored is not None
    return PersistedReportExplanationOutcome(
        pipeline_result=pipeline_result,
        structured_response=structured,
        stored_note=stored,
        context=context,
    )

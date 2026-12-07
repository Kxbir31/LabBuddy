"""Application service wrapping Phase 5 explanation generation and history."""

import datetime
import hashlib
import json
import math

from agents.explanation_context import build_explanation_context
from agents.explanation_pipeline import ExplanationPipelineResult, run_explanation_pipeline
from agents.explanation_schemas import ReportExplanationContext
from agents.explanation_service import (
    compute_test_context_fingerprint,
    generate_and_persist_explanation,
    is_explanation_stale,
)
from api.schemas.common import PaginationMeta
from api.schemas.explanations import (
    MEDICAL_DISCLAIMER,
    ExplanationHistoryData,
    ExplanationListData,
    ExplanationNoteView,
    GenerateExplanationsData,
    ReportAnalysisDetailData,
    ReportExplanationListItem,
    ReportExplanationView,
    ReportFindingItem,
)
from app.exceptions import ProcessingError, ResourceNotFoundError, ValidationAppError
from config.settings import Settings
from database.models import (
    ReportExplanationCreate,
    StoredExplanationNote,
    StoredReport,
    StoredReportExplanation,
    StoredResult,
)
from database.repository import ReportRepository
from memory.memory_service import rebuild_user_memory
from services.errors import ReportNotFoundError
from services.result_schemas import ResultStatus
from services.test_catalog import load_catalog


class ExplanationAppService:
    """Orchestrates Phase 5 explanation generation, retrieval, and history."""

    def __init__(self, repository: ReportRepository, ai_settings: Settings) -> None:
        self.repository = repository
        self.ai_settings = ai_settings
        self._catalog_names = {
            entry.test_id: entry.canonical_name for entry in load_catalog()
        }

    def generate_explanations(
        self,
        user_id: str,
        test_ids: list[str] | None = None,
    ) -> GenerateExplanationsData:
        """Generate, validate, and persist explanations using the Phase 5 pipeline."""
        available_test_ids = set(self.repository.get_user_test_ids(user_id))
        if not available_test_ids:
            raise ValidationAppError(
                "No verified laboratory tests are available to explain."
            )

        if test_ids is not None:
            cleaned = [tid.strip() for tid in test_ids if tid and tid.strip()]
            if not cleaned:
                raise ValidationAppError("At least one valid test_id is required.")
            invalid = [tid for tid in cleaned if tid not in available_test_ids]
            if invalid:
                raise ValidationAppError(
                    f"Unknown or unavailable test_id(s): {', '.join(invalid)}"
                )
            target_ids: list[str] | None = cleaned
        else:
            target_ids = None

        try:
            outcome = generate_and_persist_explanation(
                repository=self.repository,
                user_id=user_id,
                test_ids=target_ids,
                settings=self.ai_settings,
                rebuild_memory=True,
            )
        except Exception as exc:
            raise ProcessingError(
                "Unable to generate explanation at this time."
            ) from exc

        report_dates_map = self._user_report_dates(user_id)
        views: list[ExplanationNoteView] = []
        for note_id in outcome.saved_note_ids:
            stored = self.repository.get_explanation_by_id(user_id, note_id)
            if stored is not None:
                views.append(self._to_view(stored, report_dates_map))

        return GenerateExplanationsData(
            generated=views,
            pipeline_status=outcome.pipeline_result.source.value,
            disclaimer=MEDICAL_DISCLAIMER,
        )

    def list_explanations(
        self,
        user_id: str,
        page: int = 1,
        page_size: int = 20,
        test_id: str | None = None,
        source: str | None = None,
    ) -> ExplanationListData:
        """List stored explanations for the authenticated user (newest first)."""
        target_test_ids = (
            [test_id] if test_id else self.repository.get_user_test_ids(user_id)
        )
        all_notes: list[StoredExplanationNote] = []
        for tid in target_test_ids:
            all_notes.extend(
                self.repository.get_explanation_history(user_id, tid, source=source)
            )
        # Also include notes for tests whose reports might have been excluded
        # if test_id was not specified: get_user_test_ids excludes excluded reports,
        # so let's also scan owned reports' notes to ensure complete history visibility.
        if not test_id:
            seen_ids = {n.id for n in all_notes}
            for rep in self.repository.list_reports(user_id):
                for note in self.repository.get_explanations_for_report(user_id, rep.id):
                    if note.id not in seen_ids and (source is None or note.source == source):
                        all_notes.append(note)
                        seen_ids.add(note.id)

        all_notes.sort(key=lambda n: n.id, reverse=True)
        total = len(all_notes)
        total_pages = max(1, math.ceil(total / page_size)) if total > 0 else 1
        start = (page - 1) * page_size
        page_notes = all_notes[start : start + page_size]

        report_dates_map = self._user_report_dates(user_id)
        return ExplanationListData(
            items=[self._to_view(n, report_dates_map) for n in page_notes],
            pagination=PaginationMeta(
                page=page,
                page_size=page_size,
                total=total,
                total_pages=total_pages,
            ),
        )

    def get_explanation(self, user_id: str, explanation_id: int) -> ExplanationNoteView:
        """Return one owned explanation note or raise ResourceNotFoundError."""
        note = self.repository.get_explanation_by_id(user_id, explanation_id)
        if note is None:
            raise ResourceNotFoundError(f"Explanation #{explanation_id} not found.")
        return self._to_view(note, self._user_report_dates(user_id))

    def get_test_explanation_history(
        self,
        user_id: str,
        test_id: str,
        page: int = 1,
        page_size: int = 20,
        source: str | None = None,
    ) -> ExplanationHistoryData:
        """Return chronological explanation history for a single test."""
        notes = self.repository.get_explanation_history(user_id, test_id, source=source)
        # Order newest first for history comparison UI while preserving all records.
        ordered = list(reversed(notes))
        total = len(ordered)
        total_pages = max(1, math.ceil(total / page_size)) if total > 0 else 1
        start = (page - 1) * page_size
        page_notes = ordered[start : start + page_size]

        report_dates_map = self._user_report_dates(user_id)
        views = [self._to_view(n, report_dates_map) for n in page_notes]
        latest_stale = (
            is_explanation_stale(self.repository, ordered[0]) if ordered else False
        )
        return ExplanationHistoryData(
            test_id=test_id,
            test_name=self._catalog_names.get(test_id, test_id),
            latest_is_stale=latest_stale,
            items=views,
            pagination=PaginationMeta(
                page=page,
                page_size=page_size,
                total=total,
                total_pages=total_pages,
            ),
        )

    def _user_report_dates(self, user_id: str) -> dict[int, datetime.date]:
        return {rep.id: rep.report_date for rep in self.repository.list_reports(user_id)}

    def _to_view(
        self,
        note: StoredExplanationNote,
        report_dates_map: dict[int, datetime.date],
    ) -> ExplanationNoteView:
        dates = [
            report_dates_map[rid]
            for rid in note.report_ids
            if rid in report_dates_map
        ]
        return ExplanationNoteView(
            id=note.id,
            report_id=note.report_id,
            test_id=note.test_id,
            test_name=self._catalog_names.get(note.test_id, note.test_id),
            narrative=note.narrative,
            source=note.source,
            retried=note.retried,
            validation_status=note.validation_status,
            warnings=list(note.warnings),
            report_ids=list(note.report_ids),
            report_dates=dates,
            is_stale=is_explanation_stale(self.repository, note),
            created_at=note.created_at,
            disclaimer=MEDICAL_DISCLAIMER,
        )

    def list_report_summaries(self, user_id: str) -> list[ReportExplanationListItem]:
        """List all user reports with stable labels and report-explanation status."""
        reports = self.repository.list_reports(user_id)
        items: list[ReportExplanationListItem] = []
        for idx, rep in enumerate(reports, start=1):
            label = f"Lab Report {idx}"
            verified = self.repository.get_verified_results_for_report(
                user_id, rep.id, include_excluded=True
            )
            high_count = sum(1 for r in verified if r.status == ResultStatus.HIGH)
            low_count = sum(1 for r in verified if r.status == ResultStatus.LOW)
            latest = self.repository.get_latest_report_explanation(user_id, rep.id)
            stale = (
                self._is_report_explanation_stale(user_id, rep, latest)
                if latest is not None
                else False
            )
            items.append(
                ReportExplanationListItem(
                    report_id=rep.id,
                    report_label=label,
                    file_name=rep.file_name,
                    report_date=rep.report_date,
                    lab_name=rep.lab_name,
                    is_excluded=rep.is_excluded,
                    verified_test_count=len(verified),
                    abnormal_count=high_count + low_count,
                    high_count=high_count,
                    low_count=low_count,
                    has_explanation=latest is not None,
                    latest_source=latest.source if latest is not None else None,
                    latest_is_stale=stale,
                )
            )
        return items

    def get_report_analysis(
        self, user_id: str, report_id: int
    ) -> ReportAnalysisDetailData:
        """Return complete report results (abnormal-first), latest explanation, and history."""
        rep, label = self._get_owned_report_with_label(user_id, report_id)
        verified = self.repository.get_verified_results_for_report(
            user_id, report_id, include_excluded=True
        )
        history = self.repository.get_report_explanation_history(user_id, report_id)
        latest_stored = history[0] if history else None

        narratives_by_test: dict[str, str] = {}
        if latest_stored is not None:
            for item in latest_stored.findings:
                tid = item.get("test_id")
                nar = item.get("narrative")
                if isinstance(tid, str) and isinstance(nar, str):
                    narratives_by_test[tid] = nar

        high_findings: list[ReportFindingItem] = []
        low_findings: list[ReportFindingItem] = []
        other_findings: list[ReportFindingItem] = []
        normal_findings: list[ReportFindingItem] = []

        for res in verified:
            prev_val: float | None = None
            prev_date: datetime.date | None = None
            trend_label: str | None = None
            if res.test_id is not None and not rep.is_excluded:
                pts = self.repository.get_user_test_history(user_id, res.test_id)
                prior = [p for p in pts if (p.report_date, p.report_id) < (rep.report_date, rep.id)]
                if prior:
                    prev_pt = prior[-1]
                    prev_val = prev_pt.value
                    prev_date = prev_pt.report_date
                changes = self.repository.get_change_log(user_id, test_id=res.test_id)
                matching_change = next(
                    (c for c in changes if c.report_id == rep.id), None
                )
                if matching_change is not None:
                    trend_label = matching_change.label

            finding = ReportFindingItem(
                test_id=res.test_id,
                test_name=res.canonical_name or res.original_name,
                value=res.value,
                value_text=res.value_text,
                unit=res.unit,
                ref_original_text=res.ref_original_text,
                status=res.status,
                is_lab_critical=res.is_lab_critical,
                narrative=narratives_by_test.get(res.test_id) if res.test_id else None,
                previous_value=prev_val,
                previous_date=prev_date,
                trend_label=trend_label,
            )
            if res.status == ResultStatus.HIGH:
                high_findings.append(finding)
            elif res.status == ResultStatus.LOW:
                low_findings.append(finding)
            elif res.status == ResultStatus.NORMAL:
                normal_findings.append(finding)
            else:
                other_findings.append(finding)

        history_views = [
            self._to_report_explanation_view(user_id, rep, note) for note in history
        ]
        return ReportAnalysisDetailData(
            report_id=rep.id,
            report_label=label,
            file_name=rep.file_name,
            report_date=rep.report_date,
            lab_name=rep.lab_name,
            is_excluded=rep.is_excluded,
            high_findings=high_findings,
            low_findings=low_findings,
            other_findings=other_findings,
            normal_findings=normal_findings,
            latest_explanation=history_views[0] if history_views else None,
            explanation_history=history_views,
            disclaimer=MEDICAL_DISCLAIMER,
        )

    def generate_report_explanation(
        self, user_id: str, report_id: int
    ) -> ReportExplanationView:
        """Generate, validate via Phase 5, and persist one comprehensive report explanation."""
        rep, label = self._get_owned_report_with_label(user_id, report_id)
        if rep.is_excluded:
            raise ValidationAppError(
                "Cannot generate analysis for an excluded report. Include it first."
            )

        rebuild_user_memory(self.repository, user_id)
        verified = self.repository.get_verified_results_for_report(user_id, report_id)
        report_test_ids: list[str] = []
        seen_tids: set[str] = set()
        for res in verified:
            if res.test_id is not None and res.test_id not in seen_tids:
                seen_tids.add(res.test_id)
                report_test_ids.append(res.test_id)

        if not report_test_ids:
            raise ValidationAppError(
                "This report has no verified mapped laboratory tests to analyze."
            )

        try:
            context = build_explanation_context(
                self.repository, user_id, test_ids=report_test_ids
            )
            pipeline_result = run_explanation_pipeline(context, settings=self.ai_settings)
        except Exception as exc:
            raise ProcessingError(
                "Unable to generate report explanation at this time."
            ) from exc

        summary_text = self._build_report_summary_text(
            label=label,
            report=rep,
            verified_results=verified,
            context=context,
            pipeline_result=pipeline_result,
        )
        fingerprint = self._compute_report_fingerprint(report_id, context)
        referenced_report_ids = sorted(
            {
                report_id,
                *(obs.report_id for tc in context.tests for obs in tc.observations),
            }
        )
        active_validation = (
            pipeline_result.retry_validation or pipeline_result.initial_validation
        )
        validation_status = (
            active_validation.status.value if active_validation is not None else "VALID"
        )
        warnings = [
            {
                "test_id": issue.test_id,
                "severity": issue.severity.value,
                "category": issue.category,
                "message": issue.message,
            }
            for issue in (active_validation.issues if active_validation is not None else [])
        ]
        findings_payload = [
            {"test_id": f.test_id, "narrative": f.narrative}
            for f in pipeline_result.response.findings
        ]

        try:
            note_id = self.repository.save_report_explanation(
                user_id,
                ReportExplanationCreate(
                    report_id=report_id,
                    user_id=user_id,
                    report_label=label,
                    summary_text=summary_text,
                    source=pipeline_result.source.value,
                    retried=pipeline_result.retried,
                    validation_status=validation_status,
                    warnings=warnings,
                    findings=findings_payload,
                    report_ids=referenced_report_ids,
                    context_fingerprint=fingerprint,
                    model_name=self.ai_settings.model_name,
                ),
            )
        except Exception as exc:
            raise ProcessingError("Unable to persist report explanation.") from exc

        stored = next(
            (
                item
                for item in self.repository.get_report_explanation_history(user_id, report_id)
                if item.id == note_id
            ),
            None,
        )
        if stored is None:
            raise ProcessingError("Saved report explanation could not be retrieved.")
        return self._to_report_explanation_view(user_id, rep, stored)

    def _get_owned_report_with_label(
        self, user_id: str, report_id: int
    ) -> tuple[StoredReport, str]:
        try:
            rep = self.repository.get_report(report_id)
        except ReportNotFoundError as exc:
            raise ResourceNotFoundError(f"Report #{report_id} not found.") from exc
        if rep.user_id != user_id:
            raise ResourceNotFoundError(f"Report #{report_id} not found.")
        all_reports = self.repository.list_reports(user_id)
        label = next(
            (f"Lab Report {idx}" for idx, r in enumerate(all_reports, start=1) if r.id == report_id),
            f"Lab Report #{report_id}",
        )
        return rep, label

    def _compute_report_fingerprint(
        self, report_id: int, context: ReportExplanationContext
    ) -> str:
        payload = {
            "report_id": report_id,
            "tests": [
                {
                    "test_id": tc.test_id,
                    "fp": compute_test_context_fingerprint(tc),
                }
                for tc in context.tests
            ],
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _is_report_explanation_stale(
        self,
        user_id: str,
        rep: StoredReport,
        note: StoredReportExplanation,
    ) -> bool:
        if rep.is_excluded or not self.repository.are_report_ids_active(user_id, note.report_ids):
            return True
        verified = self.repository.get_verified_results_for_report(user_id, rep.id)
        test_ids = list(
            dict.fromkeys(r.test_id for r in verified if r.test_id is not None)
        )
        if not test_ids:
            return True
        fresh_ctx = build_explanation_context(self.repository, user_id, test_ids=test_ids)
        return self._compute_report_fingerprint(rep.id, fresh_ctx) != note.context_fingerprint

    def _to_report_explanation_view(
        self,
        user_id: str,
        rep: StoredReport,
        note: StoredReportExplanation,
    ) -> ReportExplanationView:
        return ReportExplanationView(
            id=note.id,
            report_id=note.report_id,
            report_label=note.report_label,
            summary_text=note.summary_text,
            source=note.source,
            retried=note.retried,
            validation_status=note.validation_status,
            warnings=list(note.warnings),
            findings=list(note.findings),
            report_ids=list(note.report_ids),
            is_stale=self._is_report_explanation_stale(user_id, rep, note),
            created_at=note.created_at,
            disclaimer=MEDICAL_DISCLAIMER,
        )

    def _build_report_summary_text(
        self,
        *,
        label: str,
        report: StoredReport,
        verified_results: list[StoredResult],
        context: ReportExplanationContext,
        pipeline_result: ExplanationPipelineResult,
    ) -> str:
        narratives = {f.test_id: f.narrative for f in pipeline_result.response.findings}
        highs = [r for r in verified_results if r.status == ResultStatus.HIGH]
        lows = [r for r in verified_results if r.status == ResultStatus.LOW]
        normals = [r for r in verified_results if r.status == ResultStatus.NORMAL]
        others = [
            r
            for r in verified_results
            if r.status not in {ResultStatus.HIGH, ResultStatus.LOW, ResultStatus.NORMAL}
        ]

        lines: list[str] = [
            f"{label} – Comprehensive Analysis ({report.report_date.isoformat()})",
            "",
            "A. Overall Summary",
            (
                f"This report contains {len(verified_results)} verified test result(s): "
                f"{len(highs)} HIGH, {len(lows)} LOW, {len(normals)} NORMAL, and "
                f"{len(others)} other/unknown."
            ),
            "",
            "B. Abnormal Findings",
        ]
        if not highs and not lows:
            lines.append("No HIGH or LOW laboratory results were observed in this report.")
        else:
            for r in highs + lows:
                name = r.canonical_name or r.original_name
                ref = r.ref_original_text or "Not provided"
                nar = narratives.get(r.test_id or "", "")
                lines.append(
                    f"- {name}: {r.value_text} {r.unit} (Reference: {ref}) — {r.status.value}. {nar}".strip()
                )

        lines.extend(["", "C. Normal Findings"])
        if not normals:
            lines.append("No NORMAL results were recorded in this report.")
        else:
            normal_names = ", ".join(r.canonical_name or r.original_name for r in normals)
            lines.append(
                f"{len(normals)} measurement(s) were within their printed reference ranges: {normal_names}."
            )

        lines.extend(["", "D. Historical Comparison"])
        comparisons: list[str] = []
        for tc in context.tests:
            if tc.transitions:
                obs_dates = {o.report_id: o.report_date.isoformat() for o in tc.observations}
                tr = tc.transitions[-1]
                prev_dt = obs_dates.get(tr.previous_report_id, f"report #{tr.previous_report_id}")
                curr_dt = obs_dates.get(tr.report_id, f"report #{tr.report_id}")
                comparisons.append(
                    f"- {tc.display_name}: previous {tr.previous_value_canonical} ({prev_dt}) -> "
                    f"latest {tr.current_value_canonical} ({curr_dt}), "
                    f"transition={tr.label}, range_differs={tr.range_differs}."
                )
        if comparisons:
            lines.extend(comparisons)
        else:
            lines.append(
                "No prior comparable historical measurements were available for tests in this report."
            )

        lines.extend(["", "E. Important Observations & Missing/Uncertain Data"])
        if others:
            other_names = ", ".join(r.canonical_name or r.original_name for r in others)
            lines.append(
                f"Measurements with UNKNOWN or unclassified status (not assumed normal): {other_names}."
            )
        else:
            lines.append(
                "All verified measurements in this report had interpretable reference ranges."
            )

        lines.extend(
            [
                "",
                "F. Conclusion",
                (
                    f"Summary generated from verified report values ({pipeline_result.source.value}). "
                    "Review abnormal or changing values with a qualified healthcare professional."
                ),
                "",
                "G. Medical Disclaimer",
                MEDICAL_DISCLAIMER,
            ]
        )
        return "\n".join(lines)

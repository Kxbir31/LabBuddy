"""Application service wrapping Phase 5 & Phase 6J-B explanation generation and history."""

import datetime
import logging
import math
import sqlite3

from agents.explanation_agent import MissingGroqApiKeyError
from agents.explanation_service import (
    generate_and_persist_explanation,
    is_explanation_stale,
)
from agents.report_explanation_service import (
    EmptyReportContextError,
    ExcludedReportError,
    is_report_explanation_stale,
)
from agents.report_explanation_service import (
    generate_report_explanation as run_report_explanation,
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
from app.exceptions import (
    AppError,
    ProcessingError,
    ProviderConfigurationError,
    ResourceNotFoundError,
    ValidationAppError,
    classify_sqlite_error,
)
from config.settings import Settings
from database.models import (
    StoredExplanationNote,
    StoredReport,
    StoredReportExplanation,
)
from database.repository import ReportRepository
from services.application.mutation_guard import (
    map_permit_domain_error,
    sync_mutation_permit,
)
from services.errors import (
    MutationBlockedByResetDomainError,
    ReportNotFoundError,
    StaleMutationPermitDomainError,
)
from services.result_schemas import ResultStatus

logger = logging.getLogger(__name__)


class ExplanationAppService:
    """Orchestrates report-level and backward-compatible test-level explanations."""

    def __init__(
        self,
        repository: ReportRepository,
        ai_settings: Settings,
        *,
        permit_ttl_seconds: float = 60.0,
    ) -> None:
        self.repository = repository
        self.ai_settings = ai_settings
        self.permit_ttl_seconds = permit_ttl_seconds
        self._catalog_names = {
            entry.parameter_id: entry.canonical_name
            for entry in repository.list_parameters(active_only=False)
        }

    def generate_explanations(
        self,
        user_id: str,
        test_ids: list[str] | None = None,
    ) -> GenerateExplanationsData:
        """Generate, validate, and persist test-level explanations (Phase 5/6E compatibility)."""
        with sync_mutation_permit(
            self.repository,
            user_id,
            "explanation_generate_all",
            ttl_seconds=self.permit_ttl_seconds,
        ) as permit:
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
                    mutation_permit=permit,
                )
            except (
                MutationBlockedByResetDomainError,
                StaleMutationPermitDomainError,
            ) as exc:
                mapped = map_permit_domain_error(exc)
                assert mapped is not None
                raise mapped from exc
            except MissingGroqApiKeyError as exc:
                raise ProviderConfigurationError(
                    "The AI explanation service is not configured right now."
                ) from exc
            except sqlite3.Error as exc:
                classified_db = classify_sqlite_error(exc)
                if classified_db is not None:
                    logger.warning(
                        "Explanation generation storage error: category=%s",
                        classified_db.error_code,
                    )
                    raise classified_db from exc
                raise
            except AppError:
                raise
            except Exception as exc:
                logger.warning("Explanation generation failed: %s", type(exc).__name__)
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
        """List stored test-level explanations for the authenticated user (newest first)."""
        target_test_ids = (
            [test_id] if test_id else self.repository.get_user_test_ids(user_id)
        )
        all_notes: list[StoredExplanationNote] = []
        for tid in target_test_ids:
            all_notes.extend(
                self.repository.get_explanation_history(user_id, tid, source=source)
            )
        if not test_id:
            seen_ids = {n.id for n in all_notes}
            for rep in self.repository.list_reports(user_id):
                for note in self.repository.get_explanations_for_report(
                    user_id, rep.id
                ):
                    if note.id not in seen_ids and (
                        source is None or note.source == source
                    ):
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
        """Return one owned test-level explanation note or raise ResourceNotFoundError."""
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
        """Return chronological test-level explanation history for a single test."""
        notes = self.repository.get_explanation_history(user_id, test_id, source=source)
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
        return {
            rep.id: rep.report_date for rep in self.repository.list_reports(user_id)
        }

    def _to_view(
        self,
        note: StoredExplanationNote,
        report_dates_map: dict[int, datetime.date],
    ) -> ExplanationNoteView:
        dates = [
            report_dates_map[rid] for rid in note.report_ids if rid in report_dates_map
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
            verified = self.repository.get_verified_results_for_report(
                user_id, rep.id, include_excluded=True
            )
            high_count = sum(1 for r in verified if r.status == ResultStatus.HIGH)
            low_count = sum(1 for r in verified if r.status == ResultStatus.LOW)
            latest = self.repository.get_latest_report_explanation(user_id, rep.id)
            stale = (
                is_report_explanation_stale(self.repository, latest)
                if latest is not None
                else False
            )
            items.append(
                ReportExplanationListItem(
                    report_id=rep.id,
                    report_label=f"Lab Report {idx}",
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
        """Return complete report-level findings (abnormal-first), latest explanation, and history."""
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
                prior = [
                    p
                    for p in pts
                    if (p.report_date, p.report_id) < (rep.report_date, rep.id)
                ]
                if prior:
                    prev_val = prior[-1].value
                    prev_date = prior[-1].report_date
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

        history_views = [self._to_report_explanation_view(note) for note in history]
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
        with sync_mutation_permit(
            self.repository,
            user_id,
            "explanation_generate_report",
            ttl_seconds=self.permit_ttl_seconds,
        ) as permit:
            try:
                outcome = run_report_explanation(
                    repository=self.repository,
                    user_id=user_id,
                    report_id=report_id,
                    settings=self.ai_settings,
                    rebuild_memory=True,
                    mutation_permit=permit,
                )
            except ReportNotFoundError as exc:
                raise ResourceNotFoundError(f"Report #{report_id} not found.") from exc
            except (ExcludedReportError, EmptyReportContextError) as exc:
                raise ValidationAppError(str(exc)) from exc
            except (
                MutationBlockedByResetDomainError,
                StaleMutationPermitDomainError,
            ) as exc:
                mapped = map_permit_domain_error(exc)
                assert mapped is not None
                raise mapped from exc
            except MissingGroqApiKeyError as exc:
                raise ProviderConfigurationError(
                    "The AI explanation service is not configured right now."
                ) from exc
            except sqlite3.Error as exc:
                classified_db = classify_sqlite_error(exc)
                if classified_db is not None:
                    logger.warning(
                        "Report explanation storage error: category=%s",
                        classified_db.error_code,
                    )
                    raise classified_db from exc
                raise
            except AppError:
                raise
            except Exception as exc:
                logger.warning(
                    "Report explanation generation failed: %s", type(exc).__name__
                )
                raise ProcessingError(
                    "Unable to generate report explanation at this time."
                ) from exc

            return self._to_report_explanation_view(outcome.stored_note)

    def list_report_explanation_history(
        self, user_id: str, report_id: int
    ) -> list[ReportExplanationView]:
        """Return all persisted report explanation versions for an owned report."""
        self._get_owned_report_with_label(user_id, report_id)
        history = self.repository.get_report_explanation_history(user_id, report_id)
        return [self._to_report_explanation_view(note) for note in history]

    def get_latest_report_explanation(
        self, user_id: str, report_id: int
    ) -> ReportExplanationView:
        """Return the latest report explanation for an owned report or raise 404."""
        self._get_owned_report_with_label(user_id, report_id)
        latest = self.repository.get_latest_report_explanation(user_id, report_id)
        if latest is None:
            raise ResourceNotFoundError(
                f"No explanation found for report #{report_id}."
            )
        return self._to_report_explanation_view(latest)

    def get_report_explanation_by_id(
        self, user_id: str, report_id: int, explanation_id: int
    ) -> ReportExplanationView:
        """Return one owned report explanation by id for report_id or raise 404."""
        self._get_owned_report_with_label(user_id, report_id)
        note = self.repository.get_report_explanation(user_id, explanation_id)
        if note is None or note.report_id != report_id:
            raise ResourceNotFoundError(f"Explanation #{explanation_id} not found.")
        return self._to_report_explanation_view(note)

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
            (
                f"Lab Report {idx}"
                for idx, r in enumerate(all_reports, start=1)
                if r.id == report_id
            ),
            f"Lab Report #{report_id}",
        )
        return rep, label

    def _to_report_explanation_view(
        self,
        note: StoredReportExplanation,
    ) -> ReportExplanationView:
        patient_limitations: list[str] = []
        if note.source.upper() == "DETERMINISTIC_FALLBACK":
            patient_limitations.append(
                "Automated AI narrative validation fell back to deterministic mode; "
                "showing verified laboratory facts and curated educational reference information only."
            )
        return ReportExplanationView(
            id=note.id,
            report_id=note.report_id,
            report_label=note.report_label,
            summary_text=note.summary_text,
            source=note.source,
            retried=note.retried,
            validation_status=note.validation_status,
            warnings=list(note.warnings),
            patient_limitations=patient_limitations,
            findings=list(note.findings),
            report_ids=list(note.report_ids),
            is_stale=is_report_explanation_stale(self.repository, note),
            created_at=note.created_at,
            disclaimer=MEDICAL_DISCLAIMER,
        )

"""Application service wrapping Phase 5 explanation generation and history."""

import datetime
import math

from agents.explanation_service import (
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
)
from app.exceptions import ProcessingError, ResourceNotFoundError, ValidationAppError
from config.settings import Settings
from database.models import StoredExplanationNote
from database.repository import ReportRepository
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
            pipeline_status=outcome.pipeline_result.validation.status.value,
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

"""Application service for PDF report upload, management, and result viewing."""

import datetime
import math
import os
import sqlite3
import tempfile
from pathlib import Path

from fastapi import UploadFile

from agents.explanation_service import is_explanation_stale
from api.schemas.common import PaginationMeta
from api.schemas.reports import (
    LabResultViewerItem,
    ReportDetailData,
    ReportExplanationSummary,
    ReportListData,
    ReportSummaryItem,
    ReportUploadData,
)
from app.exceptions import (
    ConflictError,
    PayloadTooLargeError,
    ProcessingError,
    ResourceNotFoundError,
    ValidationAppError,
)
from config.settings import Settings
from database.models import DateSource, StoredReport
from database.repository import ReportRepository
from memory.memory_service import rebuild_user_memory
from services.errors import (
    DuplicateReportError,
    NotAPdfError,
    ReportNotFoundError,
    ScannedPdfError,
    UnreadablePdfError,
)
from services.ingestion import ingest_report
from services.pdf_extractor import BYTES_PER_MEGABYTE
from services.report_parser import parse_report
from services.result_schemas import ParseStatus, ResultStatus

UPLOAD_CHUNK_SIZE = 65536


class ReportAppService:
    """Orchestrates report upload, parsing, storage, memory rebuild, and viewing."""

    def __init__(
        self,
        repository: ReportRepository,
        ai_settings: Settings,
        max_upload_size_mb: int,
    ) -> None:
        self.repository = repository
        self.ai_settings = ai_settings
        self.max_upload_size_mb = max_upload_size_mb

    async def upload_report(
        self,
        user_id: str,
        upload: UploadFile,
        report_date: datetime.date | None = None,
    ) -> ReportUploadData:
        """Stream PDF upload to temp storage, ingest, parse, persist, and rebuild memory."""
        safe_filename = Path(upload.filename or "report.pdf").name
        if not safe_filename.lower().endswith(".pdf"):
            raise ProcessingError("Only .pdf laboratory reports are supported.")

        max_bytes = self.max_upload_size_mb * BYTES_PER_MEGABYTE
        temp_path: Path | None = None
        try:
            fd, raw_temp = tempfile.mkstemp(suffix=".pdf", prefix="labbuddy_")
            temp_path = Path(raw_temp)
            total_bytes = 0
            with os.fdopen(fd, "wb") as handle:
                while True:
                    chunk = await upload.read(UPLOAD_CHUNK_SIZE)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        raise PayloadTooLargeError(
                            f"Uploaded PDF exceeds the {self.max_upload_size_mb} MB limit."
                        )
                    handle.write(chunk)

            if total_bytes == 0:
                raise ProcessingError("Uploaded PDF file is empty.")

            ingestion_settings = self.ai_settings.model_copy(
                update={"max_pdf_size_mb": self.max_upload_size_mb}
            )
            try:
                ingested = ingest_report(temp_path, settings=ingestion_settings)
            except (NotAPdfError, ScannedPdfError, UnreadablePdfError) as exc:
                raise ProcessingError(str(exc)) from exc

            ingested = ingested.model_copy(update={"file_name": safe_filename})
            runtime_catalog = self.repository.get_active_catalog_entries(
                active_only=True
            )
            outcome = parse_report(ingested, catalog=runtime_catalog)

            if report_date is not None:
                resolved_date = report_date
                date_source = DateSource.USER_CONFIRMED
            elif ingested.metadata.report_date is not None:
                resolved_date = ingested.metadata.report_date.value
                date_source = DateSource.PARSED
            else:
                raise ValidationAppError(
                    "Could not detect a report date in the PDF. "
                    "Please provide report_date (YYYY-MM-DD)."
                )

            has_needs_review = any(
                r.parse_status == ParseStatus.NEEDS_REVIEW for r in outcome.results
            )
            has_unparsed_rows = bool(outcome.unparsed_rows)
            has_no_results = len(outcome.results) == 0
            processing_status = (
                "needs_review"
                if (has_needs_review or has_unparsed_rows or has_no_results)
                else "processed"
            )
            extraction_metadata = {
                "extracted_count": len(outcome.results),
                "unparsed_row_count": len(outcome.unparsed_rows),
                "unparsed_rows": [
                    row.model_dump(mode="json") for row in outcome.unparsed_rows
                ],
                "possibly_missed_tests": [
                    hint.model_dump(mode="json")
                    for hint in outcome.possibly_missed_tests
                ],
            }

            try:
                report_id = self.repository.save_report(
                    user_id=user_id,
                    ingested=ingested,
                    outcome=outcome,
                    report_date=resolved_date,
                    date_source=date_source,
                    processing_status=processing_status,
                    extraction_metadata=extraction_metadata,
                )
            except DuplicateReportError as exc:
                raise ConflictError(str(exc)) from exc
            except sqlite3.IntegrityError as exc:
                raise ConflictError(
                    "Duplicate report: this PDF has already been uploaded."
                ) from exc

            try:
                rebuild_user_memory(self.repository, user_id)
            except Exception as exc:
                try:
                    self.repository.delete_report(report_id)
                except Exception:
                    pass
                raise ProcessingError(
                    "Report ingestion failed while updating longitudinal memory. No partial data was retained."
                ) from exc
            stored = self._get_owned_report(user_id, report_id)
            summary = self._to_report_summary(stored)
            return ReportUploadData(
                report=summary,
                processing_status=stored.processing_status,
                extracted_count=len(outcome.results),
                unparsed_row_count=len(outcome.unparsed_rows),
                possibly_missed_tests=[
                    hint.matched_alias for hint in outcome.possibly_missed_tests
                ],
            )
        finally:
            if temp_path is not None and temp_path.exists():
                temp_path.unlink(missing_ok=True)

    def list_reports(
        self,
        user_id: str,
        page: int = 1,
        page_size: int = 20,
    ) -> ReportListData:
        """Return paginated reports owned by user_id (newest first)."""
        all_reports = list(reversed(self.repository.list_reports(user_id)))
        total = len(all_reports)
        total_pages = max(1, math.ceil(total / page_size)) if total > 0 else 1
        start = (page - 1) * page_size
        page_items = all_reports[start : start + page_size]
        return ReportListData(
            items=[self._to_report_summary(r) for r in page_items],
            pagination=PaginationMeta(
                page=page,
                page_size=page_size,
                total=total,
                total_pages=total_pages,
            ),
        )

    def get_report_detail(self, user_id: str, report_id: int) -> ReportDetailData:
        """Return report metadata, structured extracted results, and linked explanations."""
        report = self._get_owned_report(user_id, report_id)
        results = self.repository.get_results_for_report(report_id)

        history_counts: dict[str, int] = {}
        profiles_cache: dict[str, tuple[str | None, int | None]] = {}
        viewer_items: list[LabResultViewerItem] = []

        for res in results:
            hist_count = 0
            watch_state: str | None = None
            streak_len: int | None = None
            if res.test_id is not None:
                if res.test_id not in history_counts:
                    history_counts[res.test_id] = len(
                        self.repository.get_user_test_history(user_id, res.test_id)
                    )
                hist_count = history_counts[res.test_id]
                if res.test_id not in profiles_cache:
                    prof = self.repository.get_test_profile(user_id, res.test_id)
                    profiles_cache[res.test_id] = (
                        (prof.watch_state, prof.streak_length)
                        if prof is not None
                        else (None, None)
                    )
                watch_state, streak_len = profiles_cache[res.test_id]

            viewer_items.append(
                LabResultViewerItem(
                    id=res.id,
                    report_id=res.report_id,
                    report_date=report.report_date,
                    original_name=res.original_name,
                    test_id=res.test_id,
                    display_name=res.canonical_name or res.original_name,
                    value=res.value,
                    value_text=res.value_text,
                    unit=res.unit,
                    unit_normalized=res.unit_normalized,
                    value_canonical=res.value_canonical,
                    ref_original_text=res.ref_original_text,
                    ref_type=res.ref_type,
                    ref_low=res.ref_low,
                    ref_high=res.ref_high,
                    status=res.status,
                    lab_flag=res.lab_flag,
                    is_lab_critical=res.is_lab_critical,
                    parse_status=res.parse_status,
                    review_reasons=list(res.review_reasons),
                    has_history=hist_count > 1,
                    history_count=hist_count,
                    derived_watch_state=watch_state,
                    derived_streak_length=streak_len,
                )
            )

        notes = self.repository.get_explanations_for_report(user_id, report_id)
        explanation_summaries = [
            ReportExplanationSummary(
                id=note.id,
                test_id=note.test_id,
                narrative=note.narrative,
                source=note.source,
                validation_status=note.validation_status,
                is_stale=is_explanation_stale(self.repository, note),
                created_at=note.created_at,
            )
            for note in notes
        ]

        return ReportDetailData(
            report=self._to_report_summary(report, results=results),
            extracted_results=viewer_items,
            explanations=explanation_summaries,
        )

    def set_report_excluded(
        self, user_id: str, report_id: int, excluded: bool
    ) -> ReportSummaryItem:
        """Exclude or include an owned report and rebuild derived memory."""
        self._get_owned_report(user_id, report_id)
        self.repository.set_report_excluded(report_id, excluded)
        rebuild_user_memory(self.repository, user_id)
        updated = self._get_owned_report(user_id, report_id)
        return self._to_report_summary(updated)

    def delete_report(self, user_id: str, report_id: int) -> None:
        """Delete an owned report (cascading results/notes) and rebuild derived memory."""
        self._get_owned_report(user_id, report_id)
        self.repository.delete_report(report_id)
        rebuild_user_memory(self.repository, user_id)

    def _get_owned_report(self, user_id: str, report_id: int) -> StoredReport:
        try:
            report = self.repository.get_report(report_id)
        except ReportNotFoundError as exc:
            raise ResourceNotFoundError(f"Report #{report_id} not found.") from exc
        if report.user_id != user_id:
            raise ResourceNotFoundError(f"Report #{report_id} not found.")
        return report

    def _to_report_summary(
        self,
        report: StoredReport,
        results: list | None = None,
    ) -> ReportSummaryItem:
        rows = (
            results
            if results is not None
            else self.repository.get_results_for_report(report.id)
        )
        abnormal_count = sum(
            1 for r in rows if r.status in {ResultStatus.LOW, ResultStatus.HIGH}
        )
        unknown_count = sum(1 for r in rows if r.status == ResultStatus.UNKNOWN)
        return ReportSummaryItem(
            id=report.id,
            file_name=report.file_name,
            report_date=report.report_date,
            date_source=report.date_source,
            date_label=report.date_label,
            lab_name=report.lab_name,
            page_count=report.page_count,
            uploaded_at=report.uploaded_at,
            is_excluded=report.is_excluded,
            result_count=len(rows),
            abnormal_count=abnormal_count,
            unknown_count=unknown_count,
        )

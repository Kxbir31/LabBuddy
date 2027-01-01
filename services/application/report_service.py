"""Application service for PDF report upload, management, and result viewing."""

import datetime
import logging
import math
import os
import sqlite3
import tempfile
from pathlib import Path

from fastapi import UploadFile

from agents.explanation_service import is_explanation_stale
from api.schemas.common import PaginationMeta
from api.schemas.reports import (
    ConfirmParameterResponseData,
    LabResultViewerItem,
    RegistryParameterOption,
    ReportDetailData,
    ReportExplanationSummary,
    ReportListData,
    ReportReviewDetailData,
    ReportSummaryItem,
    ReportUploadData,
    ResultReviewEventView,
    ReviewQueueData,
    ReviewQueueItemView,
    UnparsedRowItem,
)
from app.exceptions import (
    AppError,
    ConflictError,
    PayloadTooLargeError,
    ProcessingError,
    ResourceNotFoundError,
    StorageCorruptionError,
    ValidationAppError,
    classify_sqlite_error,
)
from config.settings import Settings
from database.models import DateSource, MutationPermit, StoredReport
from database.repository import ReportRepository
from memory.memory_service import rebuild_user_memory
from services.application.mutation_guard import (
    async_mutation_permit,
    map_permit_domain_error,
    sync_mutation_permit,
)
from services.errors import (
    DuplicateReportError,
    InvalidParameterError,
    MutationBlockedByResetDomainError,
    NotAPdfError,
    ReportNotFoundError,
    ResultNotFoundError,
    ResultResolutionConflictError,
    ScannedPdfError,
    StaleMutationPermitDomainError,
    UnreadablePdfError,
)
from services.ingestion import ingest_report
from services.pdf_extractor import BYTES_PER_MEGABYTE
from services.report_parser import parse_report
from services.result_schemas import ParseStatus, ResultStatus

UPLOAD_CHUNK_SIZE = 65536
_ORIGINAL_REBUILD_USER_MEMORY = rebuild_user_memory
logger = logging.getLogger(__name__)


class ReportAppService:
    """Orchestrates report upload, parsing, storage, memory rebuild, and viewing."""

    def __init__(
        self,
        repository: ReportRepository,
        ai_settings: Settings,
        max_upload_size_mb: int,
        *,
        permit_ttl_seconds: float = 60.0,
    ) -> None:
        self.repository = repository
        self.ai_settings = ai_settings
        self.max_upload_size_mb = max_upload_size_mb
        self.permit_ttl_seconds = permit_ttl_seconds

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

        async with async_mutation_permit(
            self.repository,
            user_id,
            "report_upload",
            ttl_seconds=self.permit_ttl_seconds,
        ) as permit:
            return await self._upload_report_with_permit(
                user_id=user_id,
                upload=upload,
                safe_filename=safe_filename,
                report_date=report_date,
                permit=permit,
            )

    async def _upload_report_with_permit(
        self,
        *,
        user_id: str,
        upload: UploadFile,
        safe_filename: str,
        report_date: datetime.date | None,
        permit: MutationPermit,
    ) -> ReportUploadData:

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

            rebuilder_hook = (
                None
                if rebuild_user_memory is _ORIGINAL_REBUILD_USER_MEMORY
                else (
                    lambda _conn, uid: rebuild_user_memory(
                        self.repository, uid, mutation_permit=permit
                    )
                )
            )
            try:
                self.repository.heartbeat_mutation_permit(
                    permit, ttl_seconds=self.permit_ttl_seconds
                )
                report_id = self.repository.save_report(
                    user_id=user_id,
                    ingested=ingested,
                    outcome=outcome,
                    report_date=resolved_date,
                    date_source=date_source,
                    processing_status=processing_status,
                    extraction_metadata=extraction_metadata,
                    rebuild_memory=True,
                    memory_rebuilder=rebuilder_hook,
                    mutation_permit=permit,
                )
            except DuplicateReportError as exc:
                raise ConflictError(str(exc)) from exc
            except (
                MutationBlockedByResetDomainError,
                StaleMutationPermitDomainError,
            ) as exc:
                mapped = map_permit_domain_error(exc)
                assert mapped is not None
                raise mapped from exc
            except AppError:
                raise
            except sqlite3.IntegrityError as exc:
                if "reports.user_id, reports.file_hash" in str(exc):
                    raise ConflictError(
                        "Duplicate report: this PDF has already been uploaded."
                    ) from exc
                logger.warning(
                    "Atomic report upload integrity failure: %s", type(exc).__name__
                )
                raise ProcessingError(
                    "Report ingestion failed while updating longitudinal memory. No partial data was retained."
                ) from exc
            except sqlite3.Error as exc:
                classified = classify_sqlite_error(exc)
                if classified is not None:
                    log_fn = (
                        logger.error
                        if isinstance(classified, StorageCorruptionError)
                        else logger.warning
                    )
                    log_fn(
                        "Report upload storage error: category=%s sqlite_error=%s",
                        classified.error_code,
                        getattr(exc, "sqlite_errorname", None) or type(exc).__name__,
                    )
                    raise classified from exc
                raise
            except Exception as exc:
                logger.warning(
                    "Atomic report upload failed and rolled back: %s",
                    type(exc).__name__,
                )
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
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError as cleanup_exc:
                    # Never turn a committed upload into a failure or mask an earlier error;
                    # do not log the local temporary file path.
                    logger.warning(
                        "Upload temporary-file cleanup failed: %s",
                        type(cleanup_exc).__name__,
                    )

    def list_reports(
        self,
        user_id: str,
        page: int = 1,
        page_size: int = 20,
    ) -> ReportListData:
        """Return paginated reports owned by user_id (newest first)."""
        page_rows, total = self.repository.list_reports_paginated_with_counts(
            user_id, page=page, page_size=page_size
        )
        total_pages = max(1, math.ceil(total / page_size)) if total > 0 else 1
        return ReportListData(
            items=[
                self._to_report_summary(report, counts=counts)
                for report, counts in page_rows
            ],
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

        param_ids = [res.test_id for res in results if res.test_id is not None]
        history_counts = self.repository.get_user_verified_history_counts(
            user_id, param_ids
        )
        profiles_map = self.repository.get_user_test_profiles_by_ids(
            user_id, param_ids
        )
        viewer_items: list[LabResultViewerItem] = []

        for res in results:
            hist_count = 0
            watch_state: str | None = None
            streak_len: int | None = None
            if res.test_id is not None:
                hist_count = history_counts.get(res.test_id, 0)
                prof = profiles_map.get(res.test_id)
                if prof is not None:
                    watch_state = prof.watch_state
                    streak_len = prof.streak_length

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
        with sync_mutation_permit(
            self.repository,
            user_id,
            "report_exclude",
            ttl_seconds=self.permit_ttl_seconds,
        ) as permit:
            self._get_owned_report(user_id, report_id)
            try:
                self.repository.set_report_excluded(
                    report_id, excluded, mutation_permit=permit
                )
                rebuild_user_memory(
                    self.repository, user_id, mutation_permit=permit
                )
            except (
                MutationBlockedByResetDomainError,
                StaleMutationPermitDomainError,
            ) as exc:
                mapped = map_permit_domain_error(exc)
                assert mapped is not None
                raise mapped from exc
            updated = self._get_owned_report(user_id, report_id)
            return self._to_report_summary(updated)

    def delete_report(self, user_id: str, report_id: int) -> None:
        """Delete an owned report (cascading results/notes) and rebuild derived memory."""
        with sync_mutation_permit(
            self.repository,
            user_id,
            "report_delete",
            ttl_seconds=self.permit_ttl_seconds,
        ) as permit:
            self._get_owned_report(user_id, report_id)
            try:
                self.repository.delete_report(report_id, mutation_permit=permit)
                rebuild_user_memory(
                    self.repository, user_id, mutation_permit=permit
                )
            except (
                MutationBlockedByResetDomainError,
                StaleMutationPermitDomainError,
            ) as exc:
                mapped = map_permit_domain_error(exc)
                assert mapped is not None
                raise mapped from exc

    # --- Day 3A: Human Review & Parameter Resolution ---

    def _to_registry_option(self, entry: object) -> RegistryParameterOption:
        from services.test_catalog import CatalogEntry

        assert isinstance(entry, CatalogEntry)
        return RegistryParameterOption(
            parameter_id=entry.parameter_id,
            canonical_name=entry.canonical_name,
            category=entry.category,
            canonical_unit=entry.canonical_unit,
            aliases=list(entry.aliases),
            supported_units=[u.text for u in entry.unit_aliases],
        )

    def _to_review_item_view(self, item: object) -> ReviewQueueItemView:
        from database.models import ReviewQueueItem

        assert isinstance(item, ReviewQueueItem)
        suggestions = (
            [
                self._to_registry_option(e)
                for e in self.repository.get_suggested_parameters(
                    item.original_name, item.unit
                )
            ]
            if item.can_confirm_parameter
            else []
        )
        return ReviewQueueItemView(
            report_id=item.report_id,
            report_date=item.report_date,
            file_name=item.file_name,
            lab_name=item.lab_name,
            processing_status=item.processing_status,
            result_id=item.result_id,
            original_name=item.original_name,
            parameter_id=item.parameter_id,
            canonical_name=item.canonical_name,
            value=item.value,
            value_text=item.value_text,
            unit=item.unit,
            ref_original_text=item.ref_original_text,
            status=item.status,
            lab_flag=item.lab_flag,
            parse_status=item.parse_status,
            review_reasons=list(item.review_reasons),
            source_page=item.source_page,
            source_position=item.source_position,
            source_method=item.source_method.value,
            source_raw_text=item.source_raw_text,
            can_confirm_parameter=item.can_confirm_parameter,
            suggested_parameters=suggestions,
        )

    def _to_review_event_view(self, ev: object) -> ResultReviewEventView:
        from database.models import ResultReviewEvent

        assert isinstance(ev, ResultReviewEvent)
        return ResultReviewEventView(
            id=ev.id,
            result_id=ev.result_id,
            report_id=ev.report_id,
            previous_parameter_id=ev.previous_parameter_id,
            new_parameter_id=ev.new_parameter_id,
            previous_parse_status=ev.previous_parse_status,
            new_parse_status=ev.new_parse_status,
            previous_review_reasons=list(ev.previous_review_reasons),
            new_review_reasons=list(ev.new_review_reasons),
            reviewer_note=ev.reviewer_note,
            reviewed_at=ev.reviewed_at,
        )

    def get_review_queue(
        self,
        user_id: str,
        report_id: int | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> ReviewQueueData:
        """Return paginated unresolved review items owned by user_id."""
        if report_id is not None:
            self._get_owned_report(user_id, report_id)
        items, total, reports_needing_review, mappable_count = (
            self.repository.get_review_queue(
                user_id=user_id,
                report_id=report_id,
                page=page,
                page_size=page_size,
            )
        )
        total_pages = max(1, math.ceil(total / page_size)) if total > 0 else 1
        return ReviewQueueData(
            items=[self._to_review_item_view(i) for i in items],
            pagination=PaginationMeta(
                page=page,
                page_size=page_size,
                total=total,
                total_pages=total_pages,
            ),
            reports_needing_review=reports_needing_review,
            mappable_count=mappable_count,
        )

    def get_report_review_detail(
        self, user_id: str, report_id: int
    ) -> ReportReviewDetailData:
        """Return reviewable results, unparsed rows, and review history for an owned report."""
        report = self._get_owned_report(user_id, report_id)
        items, _, _, _ = self.repository.get_review_queue(
            user_id=user_id, report_id=report_id, page=1, page_size=500
        )
        raw_unparsed = report.extraction_metadata.get("unparsed_rows", [])
        unparsed_rows = [
            UnparsedRowItem(
                page_number=int(r.get("page_number", 1)),
                position=int(r.get("position", 1)),
                method=str(r.get("method", "TABLE")),
                raw_text=str(r.get("raw_text", "")),
            )
            for r in raw_unparsed
            if isinstance(r, dict)
        ]
        events = self.repository.get_review_events(user_id=user_id, report_id=report_id)
        return ReportReviewDetailData(
            report=self._to_report_summary(report),
            processing_status=report.processing_status,
            items=[self._to_review_item_view(i) for i in items],
            unparsed_rows=unparsed_rows,
            review_events=[self._to_review_event_view(e) for e in events],
        )

    def search_registry_parameters(
        self, query: str = "", limit: int = 50
    ) -> list[RegistryParameterOption]:
        """Search active canonical parameters in SQLite parameter_registry."""
        entries = self.repository.search_parameters(
            query=query, active_only=True, limit=limit
        )
        return [self._to_registry_option(e) for e in entries]

    def confirm_result_parameter(
        self,
        user_id: str,
        report_id: int,
        result_id: int,
        parameter_id: str,
        reviewer_note: str = "",
    ) -> ConfirmParameterResponseData:
        """Explicitly confirm a parameter mapping, audit it, and rebuild memory."""
        with sync_mutation_permit(
            self.repository,
            user_id,
            "result_review_resolve",
            ttl_seconds=self.permit_ttl_seconds,
        ) as permit:
            try:
                updated_res, event, proc_status = (
                    self.repository.resolve_result_parameter(
                        user_id=user_id,
                        report_id=report_id,
                        result_id=result_id,
                        parameter_id=parameter_id,
                        reviewer_note=reviewer_note,
                        mutation_permit=permit,
                    )
                )
            except (ReportNotFoundError, ResultNotFoundError) as exc:
                raise ResourceNotFoundError(str(exc)) from exc
            except InvalidParameterError as exc:
                raise ValidationAppError(str(exc)) from exc
            except ResultResolutionConflictError as exc:
                raise ConflictError(str(exc)) from exc
            except (
                MutationBlockedByResetDomainError,
                StaleMutationPermitDomainError,
            ) as exc:
                mapped = map_permit_domain_error(exc)
                assert mapped is not None
                raise mapped from exc

        report = self._get_owned_report(user_id, report_id)
        hist_count = (
            len(self.repository.get_user_test_history(user_id, updated_res.parameter_id))
            if updated_res.parameter_id is not None
            else 0
        )
        prof = (
            self.repository.get_test_profile(user_id, updated_res.parameter_id)
            if updated_res.parameter_id is not None
            else None
        )
        viewer_item = LabResultViewerItem(
            id=updated_res.id,
            report_id=updated_res.report_id,
            report_date=report.report_date,
            original_name=updated_res.original_name,
            test_id=updated_res.parameter_id,
            display_name=updated_res.canonical_name or updated_res.original_name,
            value=updated_res.value,
            value_text=updated_res.value_text,
            unit=updated_res.unit,
            unit_normalized=updated_res.unit_normalized,
            value_canonical=updated_res.value_canonical,
            ref_original_text=updated_res.ref_original_text,
            ref_type=updated_res.ref_type,
            ref_low=updated_res.ref_low,
            ref_high=updated_res.ref_high,
            status=updated_res.status,
            lab_flag=updated_res.lab_flag,
            is_lab_critical=updated_res.is_lab_critical,
            parse_status=updated_res.parse_status,
            review_reasons=list(updated_res.review_reasons),
            has_history=hist_count > 1,
            history_count=hist_count,
            derived_watch_state=prof.watch_state if prof else None,
            derived_streak_length=prof.streak_length if prof else None,
        )
        return ConfirmParameterResponseData(
            result=viewer_item,
            review_event=self._to_review_event_view(event),
            processing_status=proc_status,
        )

    def get_review_history(
        self,
        user_id: str,
        report_id: int | None = None,
        result_id: int | None = None,
    ) -> list[ResultReviewEventView]:
        """Return append-only review events for an owned report or result."""
        if report_id is not None:
            self._get_owned_report(user_id, report_id)
        events = self.repository.get_review_events(
            user_id=user_id, report_id=report_id, result_id=result_id
        )
        return [self._to_review_event_view(e) for e in events]

    def _get_owned_report(self, user_id: str, report_id: int) -> StoredReport:
        try:
            report = self.repository.get_report(report_id)
        except ReportNotFoundError as exc:
            raise ResourceNotFoundError(f"Report #{report_id} not found.") from exc
        if report.user_id != user_id:
            raise ResourceNotFoundError(f"Report #{report_id} not found.")
        return report

    @staticmethod
    def _extract_unparsed_row_count(extraction_metadata: object) -> int:
        """Derive unparsed row count safely from stored extraction metadata."""
        if not isinstance(extraction_metadata, dict):
            return 0
        raw_rows = extraction_metadata.get("unparsed_rows")
        if isinstance(raw_rows, list):
            return len(raw_rows)
        raw_count = extraction_metadata.get("unparsed_row_count")
        if isinstance(raw_count, int) and not isinstance(raw_count, bool):
            return max(0, raw_count)
        return 0

    def _to_report_summary(
        self,
        report: StoredReport,
        results: list | None = None,
        counts: dict[str, int] | None = None,
    ) -> ReportSummaryItem:
        unparsed_row_count = self._extract_unparsed_row_count(
            report.extraction_metadata
        )
        if counts is not None:
            result_count = counts.get("result_count", 0)
            verified_count = counts.get("verified_count", 0)
            needs_review_count = counts.get("needs_review_count", 0)
            abnormal_count = counts.get("abnormal_count", 0)
            unknown_count = counts.get("unknown_count", 0)
        else:
            rows = (
                results
                if results is not None
                else self.repository.get_results_for_report(report.id)
            )
            result_count = len(rows)
            verified_count = sum(
                1 for r in rows if r.parse_status == ParseStatus.VERIFIED
            )
            needs_review_count = sum(
                1 for r in rows if r.parse_status == ParseStatus.NEEDS_REVIEW
            )
            abnormal_count = sum(
                1 for r in rows if r.status in {ResultStatus.LOW, ResultStatus.HIGH}
            )
            unknown_count = sum(
                1 for r in rows if r.status == ResultStatus.UNKNOWN
            )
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
            processing_status=report.processing_status,
            result_count=result_count,
            verified_count=verified_count,
            needs_review_count=needs_review_count,
            unparsed_row_count=unparsed_row_count,
            abnormal_count=abnormal_count,
            unknown_count=unknown_count,
        )

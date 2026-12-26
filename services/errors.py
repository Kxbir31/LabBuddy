"""Custom exceptions for PDF report ingestion."""


class ReportIngestionError(Exception):
    """Base exception for all report ingestion failures."""


class NotAPdfError(ReportIngestionError):
    """Raised when the input path is missing, oversized, or not a valid PDF."""


class ScannedPdfError(ReportIngestionError):
    """Raised when a PDF contains too little readable text and appears scanned."""


class UnreadablePdfError(ReportIngestionError):
    """Raised when a PDF is corrupted or password-protected."""


class DuplicateReportError(ReportIngestionError):
    """Raised when a report with the same (user_id, file_hash) already exists."""

    def __init__(self, existing_report_id: int, existing_report_date: str) -> None:
        self.existing_report_id = existing_report_id
        self.existing_report_date = existing_report_date
        super().__init__(
            f"Duplicate report: already saved as report #{existing_report_id} "
            f"with date {existing_report_date}."
        )


class ReportNotFoundError(ReportIngestionError):
    """Raised when a requested report id does not exist in storage."""


class ResultNotFoundError(ReportIngestionError):
    """Raised when a requested result id does not exist in the owned report."""


class InvalidParameterError(ReportIngestionError):
    """Raised when a selected parameter_id is unknown or inactive."""


class ResultResolutionConflictError(ReportIngestionError):
    """Raised when a result is already verified or ineligible for parameter confirmation."""


class ResetOperationNotFoundError(Exception):
    """Raised when a reset operation does not exist or is not owned by the caller."""


class ResetOperationActiveError(Exception):
    """Raised when a user already has an active (non-completed) reset operation."""


class InvalidResetTransitionError(Exception):
    """Raised when a requested reset state-machine transition is not permitted."""


class MutationBlockedByResetDomainError(Exception):
    """Raised when a mutation is rejected because user reset admission is closed."""


class StaleMutationPermitDomainError(Exception):
    """Raised when an in-flight mutation attempts to commit with an expired/invalid permit."""


class StaleResetClaimDomainError(Exception):
    """Raised when a reset worker holds an expired, unowned, or superseded claim generation."""

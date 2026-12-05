"""Custom exceptions for PDF report ingestion."""


class ReportIngestionError(Exception):
    """Base exception for all report ingestion failures."""


class NotAPdfError(ReportIngestionError):
    """Raised when the input path is missing, oversized, or not a valid PDF."""


class ScannedPdfError(ReportIngestionError):
    """Raised when a PDF contains too little readable text and appears scanned."""


class UnreadablePdfError(ReportIngestionError):
    """Raised when a PDF is corrupted or password-protected."""

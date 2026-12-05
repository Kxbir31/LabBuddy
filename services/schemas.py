"""Pydantic schemas for raw PDF ingestion outputs."""

import datetime

from pydantic import BaseModel, Field


class RawTableRow(BaseModel):
    """A single raw table row extracted from a PDF page with its provenance."""

    page_number: int = Field(ge=1)
    row_index: int = Field(ge=1)
    cells: list[str]


class LabeledDate(BaseModel):
    """A parsed date paired with the label text it appeared under."""

    value: datetime.date
    label: str
    is_ambiguous: bool = False


class ReportMetadata(BaseModel):
    """Best-effort metadata extracted from a blood report PDF."""

    report_date: LabeledDate | None
    lab_name: str | None
    page_count: int = Field(ge=0)


class IngestedReport(BaseModel):
    """Complete raw extraction result for one ingested PDF report."""

    file_name: str
    file_hash: str
    page_texts: list[str]
    raw_rows: list[RawTableRow]
    metadata: ReportMetadata

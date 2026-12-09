"""Pydantic contracts for laboratory-report semantic chunks and retrieval metadata."""

from __future__ import annotations

import datetime
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field


class ChunkContentType(str, Enum):
    """Logical role of a semantic chunk within a laboratory report."""

    REPORT_HEADER = "report_header"
    TEST_GROUP = "test_group"
    TEST_OBSERVATION = "test_observation"
    NARRATIVE_SECTION = "narrative_section"
    HISTORICAL_COMPARISON = "historical_comparison"


class RetrievalScope(str, Enum):
    """Supported retrieval isolation boundaries."""

    USER = "user"
    REPORT = "report"


class ChunkMetadata(BaseModel):
    """Structured metadata linking every semantic chunk to its user, report, and tests."""

    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(min_length=1)
    report_id: int = Field(ge=1)
    chunk_id: str = Field(min_length=1)
    chunk_index: int = Field(ge=0)
    section_name: str = Field(min_length=1)
    document_type: str = "laboratory_report"
    content_type: ChunkContentType
    source_reference: str = Field(min_length=1)
    report_date: str = Field(min_length=1)
    test_ids: list[str] = Field(default_factory=list)
    created_at: datetime.datetime = Field(
        default_factory=lambda: datetime.datetime.now(datetime.timezone.utc)
    )


class SemanticChunk(BaseModel):
    """A self-contained semantic chunk prepared for dense and keyword indexing."""

    model_config = ConfigDict(extra="forbid")

    chunk_id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    content_hash: str = Field(min_length=1)
    metadata: ChunkMetadata


class RetrievedChunk(BaseModel):
    """A semantic chunk returned from vector retrieval with its similarity score."""

    model_config = ConfigDict(extra="forbid")

    chunk_id: str
    text: str
    score: float
    metadata: ChunkMetadata

"""Deterministic semantic chunking for digital laboratory reports."""

from __future__ import annotations

import datetime
import hashlib
import re
from dataclasses import dataclass

from database.models import StoredResult
from retrieval.schemas import ChunkContentType, ChunkMetadata, SemanticChunk
from services.result_schemas import ParseStatus, ParsedResult
from services.schemas import IngestedReport
from services.test_catalog import load_catalog

DEFAULT_MAX_CHARS = 900
DEFAULT_MAX_TESTS_PER_CHUNK = 6
DEFAULT_TEST_OVERLAP = 1

SECTION_HEADING_PATTERN = re.compile(
    r"^\s*(?:"
    r"interpretation|clinical\s+notes?|comments?|summary|impression|"
    r"remarks?|methodology|findings|recommendations?|note|disclaimer|"
    r"complete\s+blood\s+count|cbc|lipid\s+profile|lipid\s+panel|"
    r"liver\s+function(?:\s+test)?|renal\s+function(?:\s+test)?|"
    r"kidney\s+function|thyroid\s+(?:profile|panel)|metabolic\s+panel|"
    r"vitamins?\s*(?:&|and)?\s*iron"
    r")\s*:?\s*$",
    re.IGNORECASE,
)

SENTENCE_SPLIT_PATTERN = re.compile(r"(?<=[.!?])\s+")


@dataclass(frozen=True)
class _NormalizedObservation:
    test_id: str | None
    display_name: str
    value_text: str
    unit: str
    ref_text: str
    status: str
    page_number: int
    category: str


def _build_category_map() -> dict[str, str]:
    return {entry.test_id: entry.category for entry in load_catalog()}


def _normalize_result(
    item: ParsedResult | StoredResult,
    category_map: dict[str, str],
) -> _NormalizedObservation | None:
    if item.parse_status != ParseStatus.VERIFIED:
        return None
    if isinstance(item, ParsedResult):
        ref_text = item.reference.original_text.strip() or "Not provided"
        page = item.source.page_number
        display_name = item.canonical_name or item.original_name
    else:
        ref_text = item.ref_original_text.strip() or "Not provided"
        page = item.source_page
        display_name = item.canonical_name or item.original_name

    category = (
        category_map.get(item.test_id, "Laboratory Results")
        if item.test_id
        else "Laboratory Results"
    )
    return _NormalizedObservation(
        test_id=item.test_id,
        display_name=display_name,
        value_text=item.value_text.strip() or (
            str(item.value) if item.value is not None else "N/A"
        ),
        unit=item.unit.strip(),
        ref_text=ref_text,
        status=item.status.value,
        page_number=page,
        category=category,
    )


def _format_observation_line(
    obs: _NormalizedObservation,
    report_date_iso: str,
    file_name: str,
) -> str:
    id_part = f" ({obs.test_id})" if obs.test_id else ""
    unit_part = f" {obs.unit}" if obs.unit else ""
    return (
        f"- {obs.display_name}{id_part}: {obs.value_text}{unit_part} | "
        f"Reference Range: {obs.ref_text} | Status: {obs.status} | "
        f"Date: {report_date_iso} | Source: {file_name} (p.{obs.page_number})"
    )


def _make_chunk(
    *,
    user_id: str,
    report_id: int,
    chunk_index: int,
    section_name: str,
    content_type: ChunkContentType,
    source_reference: str,
    report_date_iso: str,
    test_ids: list[str],
    text: str,
) -> SemanticChunk:
    normalized_text = text.strip()
    digest_input = (
        f"{user_id}|{report_id}|{content_type.value}|{section_name}|{normalized_text}"
    )
    content_hash = hashlib.sha256(digest_input.encode("utf-8")).hexdigest()
    chunk_id = f"rep_{report_id}_chk_{chunk_index:04d}_{content_hash[:8]}"
    metadata = ChunkMetadata(
        user_id=user_id,
        report_id=report_id,
        chunk_id=chunk_id,
        chunk_index=chunk_index,
        section_name=section_name,
        content_type=content_type,
        source_reference=source_reference,
        report_date=report_date_iso,
        test_ids=sorted({tid for tid in test_ids if tid}),
    )
    return SemanticChunk(
        chunk_id=chunk_id,
        text=normalized_text,
        content_hash=content_hash,
        metadata=metadata,
    )


def _looks_like_tabular_row(line: str, known_names: set[str]) -> bool:
    """Return True when a raw PDF line simply duplicates an already-chunked test row."""
    lowered = line.lower()
    if any(name in lowered for name in known_names) and re.search(r"\d", line):
        return True
    return False


def _extract_narrative_sections(
    page_texts: list[str],
    known_names: set[str],
) -> list[tuple[int, str, str]]:
    """Extract (page_number, section_name, body_text) narrative blocks from PDF pages."""
    sections: list[tuple[int, str, str]] = []
    for page_idx, page_text in enumerate(page_texts, start=1):
        current_section = "Report Narrative"
        current_lines: list[str] = []

        def _flush() -> None:
            body = "\n".join(current_lines).strip()
            if len(body) >= 25:
                sections.append((page_idx, current_section, body))

        for raw_line in page_text.splitlines():
            line = " ".join(raw_line.split())
            if not line:
                _flush()
                current_lines = []
                continue
            if SECTION_HEADING_PATTERN.match(line):
                _flush()
                current_lines = []
                current_section = line.rstrip(":").strip()
                continue
            if _looks_like_tabular_row(line, known_names):
                continue
            current_lines.append(line)
        _flush()
    return sections


def _split_text_with_sentence_overlap(
    text: str,
    max_chars: int,
) -> list[str]:
    """Split long narrative prose on sentence boundaries with 1-sentence overlap."""
    if len(text) <= max_chars:
        return [text]

    sentences = [s.strip() for s in SENTENCE_SPLIT_PATTERN.split(text) if s.strip()]
    if not sentences:
        return [text[i : i + max_chars] for i in range(0, len(text), max_chars)]

    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    for sentence in sentences:
        add_len = len(sentence) + (1 if current else 0)
        if current and current_len + add_len > max_chars:
            chunks.append(" ".join(current))
            overlap = current[-1]
            current = [overlap, sentence] if len(overlap) < max_chars // 2 else [sentence]
            current_len = sum(len(s) for s in current) + max(len(current) - 1, 0)
        else:
            current.append(sentence)
            current_len += add_len

    if current:
        chunks.append(" ".join(current))
    return chunks


def chunk_laboratory_report(
    *,
    user_id: str,
    report_id: int,
    report_date: datetime.date,
    file_name: str,
    lab_name: str | None,
    ingested: IngestedReport,
    parsed_results: list[ParsedResult] | list[StoredResult],
    historical_comparisons: list[str] | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    max_tests_per_chunk: int = DEFAULT_MAX_TESTS_PER_CHUNK,
) -> list[SemanticChunk]:
    """Segment a laboratory report deterministically into context-preserving semantic chunks."""
    report_date_iso = report_date.isoformat()
    category_map = _build_category_map()
    observations: list[_NormalizedObservation] = []
    for item in parsed_results:
        norm = _normalize_result(item, category_map)
        if norm is not None:
            observations.append(norm)

    chunks: list[SemanticChunk] = []
    idx = 0

    # 1. Report Overview / Header Chunk
    abnormal_labels = [
        f"{o.display_name} ({o.value_text} {o.unit}, {o.status})".strip()
        for o in observations
        if o.status in ("HIGH", "LOW")
    ]
    unknown_labels = [o.display_name for o in observations if o.status == "UNKNOWN"]
    header_lines = [
        f"Laboratory Report Overview: {file_name}",
        f"Report Date: {report_date_iso} | Laboratory: {lab_name or 'Not specified'} | Pages: {ingested.metadata.page_count}",
        f"Verified Measurements: {len(observations)}",
        (
            f"Abnormal Findings ({len(abnormal_labels)}): " + "; ".join(abnormal_labels)
            if abnormal_labels
            else "Abnormal Findings (0): None recorded."
        ),
    ]
    if unknown_labels:
        header_lines.append(
            f"Unknown / Missing Reference ({len(unknown_labels)}): "
            + ", ".join(unknown_labels)
        )
    chunks.append(
        _make_chunk(
            user_id=user_id,
            report_id=report_id,
            chunk_index=idx,
            section_name="Report Overview",
            content_type=ChunkContentType.REPORT_HEADER,
            source_reference=f"{file_name} | p.1",
            report_date_iso=report_date_iso,
            test_ids=[o.test_id for o in observations if o.test_id],
            text="\n".join(header_lines),
        )
    )
    idx += 1

    # 2. Panel-grouped Verified Test Chunks (preserving value + unit + range + status together)
    grouped: dict[str, list[_NormalizedObservation]] = {}
    for obs in observations:
        grouped.setdefault(obs.category, []).append(obs)

    for category, group_obs in grouped.items():
        step = max(1, max_tests_per_chunk - DEFAULT_TEST_OVERLAP)
        start = 0
        while start < len(group_obs):
            window = group_obs[start : start + max_tests_per_chunk]
            lines = [
                f"Section: {category} (Report: {file_name}, Date: {report_date_iso})"
            ]
            for obs in window:
                lines.append(_format_observation_line(obs, report_date_iso, file_name))

            chunk_text = "\n".join(lines)
            # If character budget is exceeded with multiple items, trim window safely.
            while len(chunk_text) > max_chars and len(window) > 1:
                window = window[:-1]
                chunk_text = "\n".join(
                    [lines[0]]
                    + [_format_observation_line(o, report_date_iso, file_name) for o in window]
                )

            pages = sorted({o.page_number for o in window})
            page_ref = f"p.{pages[0]}" if len(pages) == 1 else f"pp.{pages[0]}-{pages[-1]}"
            content_type = (
                ChunkContentType.TEST_OBSERVATION
                if len(window) == 1
                else ChunkContentType.TEST_GROUP
            )
            chunks.append(
                _make_chunk(
                    user_id=user_id,
                    report_id=report_id,
                    chunk_index=idx,
                    section_name=category,
                    content_type=content_type,
                    source_reference=f"{file_name} | {page_ref}",
                    report_date_iso=report_date_iso,
                    test_ids=[o.test_id for o in window if o.test_id],
                    text=chunk_text,
                )
            )
            idx += 1

            if start + len(window) >= len(group_obs):
                break
            start += max(1, len(window) - DEFAULT_TEST_OVERLAP) if len(window) > 1 else 1
            if step < 1:
                break

    # 3. Narrative / Interpretation / Commentary Sections from PDF text
    known_names = {o.display_name.lower() for o in observations}
    narrative_blocks = _extract_narrative_sections(ingested.page_texts, known_names)
    for page_num, section_name, body in narrative_blocks:
        for piece in _split_text_with_sentence_overlap(body, max_chars):
            text = (
                f"Section: {section_name} (Report: {file_name}, Date: {report_date_iso})\n"
                f"{piece}"
            )
            chunks.append(
                _make_chunk(
                    user_id=user_id,
                    report_id=report_id,
                    chunk_index=idx,
                    section_name=section_name,
                    content_type=ChunkContentType.NARRATIVE_SECTION,
                    source_reference=f"{file_name} | p.{page_num}",
                    report_date_iso=report_date_iso,
                    test_ids=[],
                    text=text,
                )
            )
            idx += 1

    # 4. Optional Historical Comparison Chunks
    if historical_comparisons:
        comp_body = "\n".join(f"- {item.strip()}" for item in historical_comparisons if item.strip())
        if comp_body:
            for piece in _split_text_with_sentence_overlap(comp_body, max_chars):
                chunks.append(
                    _make_chunk(
                        user_id=user_id,
                        report_id=report_id,
                        chunk_index=idx,
                        section_name="Historical Comparison",
                        content_type=ChunkContentType.HISTORICAL_COMPARISON,
                        source_reference=f"{file_name} | Historical",
                        report_date_iso=report_date_iso,
                        test_ids=[],
                        text=(
                            f"Historical Comparisons (Report: {file_name}, Date: {report_date_iso})\n"
                            f"{piece}"
                        ),
                    )
                )
                idx += 1

    return chunks

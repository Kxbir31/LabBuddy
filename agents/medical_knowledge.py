"""Curated, non-diagnostic medical reference knowledge for LabBuddy."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

KNOWLEDGE_PATH = (
    Path(__file__).resolve().parent.parent / "config" / "medical_knowledge.json"
)


class MedicalKnowledgeEntry(BaseModel):
    """Structured educational reference entry for a single laboratory test."""

    model_config = ConfigDict(extra="forbid")

    test_id: str
    canonical_name: str
    panel: str
    what_it_measures: str
    physiological_role: str
    high_meaning: str
    low_meaning: str
    common_high_explanations: list[str] = Field(default_factory=list)
    common_low_explanations: list[str] = Field(default_factory=list)
    related_tests: list[str] = Field(default_factory=list)
    interpretation_limitations: str
    precautionary_guidance: str
    when_to_seek_care: str
    doctor_questions: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)


@lru_cache(maxsize=1)
def load_medical_knowledge() -> dict[str, MedicalKnowledgeEntry]:
    """Load and validate all curated medical knowledge entries from JSON."""
    if not KNOWLEDGE_PATH.exists():
        return {}
    raw = json.loads(KNOWLEDGE_PATH.read_text(encoding="utf-8"))
    entries = raw.get("entries", {})
    return {
        test_id: MedicalKnowledgeEntry(**payload)
        for test_id, payload in entries.items()
    }


def get_medical_knowledge(test_id: str) -> MedicalKnowledgeEntry | None:
    """Return the curated medical knowledge entry for ``test_id``, if available."""
    return load_medical_knowledge().get(test_id)


def get_medical_knowledge_for_report(
    test_ids: list[str],
) -> dict[str, MedicalKnowledgeEntry]:
    """Return curated knowledge entries for all matching ``test_ids`` in order."""
    catalog = load_medical_knowledge()
    result: dict[str, MedicalKnowledgeEntry] = {}
    for test_id in test_ids:
        entry = catalog.get(test_id)
        if entry is not None:
            result[test_id] = entry
    return result


def missing_knowledge_notice(canonical_name: str) -> str:
    """Return an explicit non-diagnostic notice when a test lacks curated knowledge."""
    return (
        f"Curated educational reference details for {canonical_name} are not yet "
        "available in LabBuddy's local knowledge base. Please review this result "
        "directly with your clinician using the printed laboratory reference interval."
    )

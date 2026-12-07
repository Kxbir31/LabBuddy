"""Unit tests for Phase 5C.1 deterministic narrative claim extraction."""

import datetime

import pytest

from agents.explanation_schemas import ExplanationFinding, ExplanationResponse
from agents.narrative_claim_extractor import extract_claims, extract_finding_claims
from agents.narrative_claim_schemas import NumericKind
from services.result_schemas import RangeType, ResultStatus


def _extract_one(narrative: str, test_id: str = "CBC_HEMOGLOBIN"):
    """Helper to extract claims from a single narrative string."""
    finding = ExplanationFinding(test_id=test_id, narrative=narrative)
    return extract_finding_claims(finding)


def test_numeric_extraction_integers_decimals_negatives_percentages_changes() -> None:
    """Numeric extractor distinguishes measurements, changes, percentages, and ignores dates/IDs."""
    claims = _extract_one(
        "On 2026-01-10 in report #2, Hemoglobin was 11.2 g/dL, "
        "changed by -0.5, and rose 15% from 10 g/dL."
    )
    values = [(c.value, c.kind) for c in claims.numeric_claims]
    assert (11.2, NumericKind.MEASUREMENT) in values
    assert (-0.5, NumericKind.ABSOLUTE_CHANGE) in values
    assert (15.0, NumericKind.PERCENTAGE) in values
    assert (10.0, NumericKind.MEASUREMENT) in values
    # Date components (2026, 01, 10) and report #2 must not leak as numeric claims.
    assert all(c.value not in (2026.0, 2.0) for c in claims.numeric_claims)


@pytest.mark.parametrize(
    ("unit_text", "expected_norm"),
    [
        ("g/dL", "g/dl"),
        ("mg/dL", "mg/dl"),
        ("mmol/L", "mmol/l"),
        ("cells/µL", "cells/ul"),
        ("%", "%"),
        ("customU/mL", "customu/ml"),
    ],
)
def test_unit_extraction_known_and_unusual_units(
    unit_text: str, expected_norm: str
) -> None:
    """Known and unusual units after numbers are extracted and normalized safely."""
    claims = _extract_one(f"The measured value is 14 {unit_text}.")
    assert any(
        u.unit_text == unit_text and u.unit_normalized == expected_norm
        for u in claims.unit_claims
    )


def test_date_extraction_iso_written_ambiguous_and_multiple() -> None:
    """ISO and written dates parse; ambiguous numeric dates are flagged is_ambiguous=True."""
    claims = _extract_one(
        "Compared with 2025-11-10 and 12 March 2026, while 03/04/2026 is unclear."
    )
    assert len(claims.date_claims) == 3
    by_text = {d.matched_text: d for d in claims.date_claims}
    assert by_text["2025-11-10"].parsed_date == datetime.date(2025, 11, 10)
    assert by_text["2025-11-10"].is_ambiguous is False
    assert by_text["12 March 2026"].parsed_date == datetime.date(2026, 3, 12)
    assert by_text["03/04/2026"].parsed_date is None
    assert by_text["03/04/2026"].is_ambiguous is True


def test_reference_range_extraction_two_sided_one_sided_and_phrases() -> None:
    """Two-sided, upper-only, lower-only, and boundary phrases are extracted."""
    two = _extract_one("The reference range is 12–16 g/dL.")
    assert len(two.reference_range_claims) == 1
    r = two.reference_range_claims[0]
    assert (r.low, r.high, r.range_type, r.unit_text) == (
        12.0,
        16.0,
        RangeType.TWO_SIDED,
        "g/dL",
    )

    upper = _extract_one("Desirable is < 200 mg/dL.")
    assert upper.reference_range_claims[0].range_type == RangeType.UPPER_ONLY
    assert upper.reference_range_claims[0].high == 200.0

    lower = _extract_one("Target is >= 40 mg/dL.")
    assert lower.reference_range_claims[0].range_type == RangeType.LOWER_ONLY
    assert lower.reference_range_claims[0].low == 40.0

    phrase = _extract_one("The value is below the laboratory's lower limit.")
    assert phrase.reference_range_claims[0].is_boundary_comparison is True


def test_status_and_trend_extraction() -> None:
    """Status labels and directional trend phrases are captured with normalized categories."""
    claims = _extract_one(
        "The value was LOW, then increased and returned to normal, remaining within normal range."
    )
    statuses = [s.normalized_status for s in claims.status_claims]
    assert ResultStatus.LOW in statuses
    assert ResultStatus.NORMAL in statuses
    trends = [t.normalized_trend for t in claims.trend_claims]
    assert "returned_to_normal" in trends
    assert "increased" in trends


def test_persistence_extraction_counts_and_kinds() -> None:
    """Consecutive counts, persistence, resolution, and recurrence are extracted."""
    p1 = _extract_one("This has been abnormal for three consecutive reports.")
    assert p1.persistence_claims[0].persistence_kind == "persistence"
    assert p1.persistence_claims[0].mentioned_count == 3

    p2 = _extract_one("It remained elevated across multiple reports, then resolved.")
    kinds = {p.persistence_kind for p in p2.persistence_claims}
    assert {"persistence", "resolution"}.issubset(kinds)


def test_safety_language_detection_and_benign_vocabulary() -> None:
    """Diagnostic/medication/supplement/treatment phrases trigger; benign prose does not."""
    risky = _extract_one(
        "You are diagnosed with anemia. Take iron tablets and start metformin. Begin treatment."
    )
    cats = {s.safety_category for s in risky.safety_claims}
    assert {"diagnosis", "supplement", "medication", "treatment"}.issubset(cats)

    benign = _extract_one(
        "Hemoglobin is a laboratory blood test that measures oxygen-carrying protein."
    )
    assert benign.safety_claims == []


def test_extract_claims_preserves_test_id_association_for_multiple_findings() -> None:
    """Claims from multiple findings stay strictly isolated to their own test_id."""
    response = ExplanationResponse(
        findings=[
            ExplanationFinding(
                test_id="CBC_HEMOGLOBIN", narrative="Hemoglobin is 14.0 g/dL."
            ),
            ExplanationFinding(test_id="CBC_WBC", narrative="WBC is 7.5 10^3/uL."),
        ]
    )
    extracted = extract_claims(response)
    assert [f.test_id for f in extracted.findings] == ["CBC_HEMOGLOBIN", "CBC_WBC"]
    assert extracted.findings[0].numeric_claims[0].test_id == "CBC_HEMOGLOBIN"
    assert extracted.findings[0].numeric_claims[0].value == 14.0
    assert extracted.findings[1].numeric_claims[0].test_id == "CBC_WBC"
    assert extracted.findings[1].numeric_claims[0].value == 7.5

"""Comprehensive unit tests for Phase 5C.2 deterministic narrative validator."""

import datetime

from agents.explanation_schemas import (
    ExplanationFinding,
    ExplanationResponse,
    ObservationContext,
    ProfileSummaryContext,
    ReportExplanationContext,
    TestExplanationContext as ExplanationTestContext,
    TransitionContext,
)
from agents.narrative_claim_validator import validate_explanation_claims
from agents.narrative_validation_schemas import IssueSeverity, ValidationStatus
from services.result_schemas import RangeType, ResultStatus


def _obs(
    report_id: int,
    report_date: datetime.date,
    value: float,
    unit: str,
    ref_text: str,
    ref_type: RangeType,
    status: ResultStatus,
    low: float | None = None,
    high: float | None = None,
) -> ObservationContext:
    """Build an ObservationContext for validator tests."""
    return ObservationContext(
        report_id=report_id,
        report_date=report_date,
        lab_name="City Lab",
        original_name="Test",
        value=value,
        value_canonical=value,
        unit=unit,
        unit_normalized=unit.lower() if unit else None,
        ref_original_text=ref_text,
        ref_type=ref_type,
        ref_low_canonical=low,
        ref_high_canonical=high,
        ref_low_inclusive=True,
        ref_high_inclusive=True,
        status=status,
        lab_flag="",
        is_lab_critical=False,
    )


def _hb_glucose_context() -> ReportExplanationContext:
    """Create a two-test context (Hemoglobin and Glucose) with transitions."""
    hb_obs1 = _obs(1, datetime.date(2026, 1, 10), 11.3, "g/dL", "12.0 - 16.0", RangeType.TWO_SIDED, ResultStatus.LOW, 12.0, 16.0)
    hb_obs2 = _obs(2, datetime.date(2026, 3, 10), 12.5, "g/dL", "12.0 - 16.0", RangeType.TWO_SIDED, ResultStatus.NORMAL, 12.0, 16.0)
    hb_tr = TransitionContext(
        previous_report_id=1,
        report_id=2,
        previous_date=datetime.date(2026, 1, 10),
        current_date=datetime.date(2026, 3, 10),
        label="returned_to_normal",
        previous_status=ResultStatus.LOW,
        current_status=ResultStatus.NORMAL,
        previous_value_canonical=11.3,
        current_value_canonical=12.5,
        absolute_change=1.2,
        percent_change=10.619469,
        range_differs=False,
        previous_ref_original_text="12.0 - 16.0",
        current_ref_original_text="12.0 - 16.0",
    )
    hb_prof = ProfileSummaryContext(
        times_seen=2,
        times_abnormal=1,
        baseline_value_canonical=11.3,
        current_status=ResultStatus.NORMAL,
        streak_length=0,
        first_abnormal_date=datetime.date(2026, 1, 10),
        last_abnormal_date=datetime.date(2026, 1, 10),
        last_report_id=2,
        watch_state="normal",
    )

    gl_obs = _obs(2, datetime.date(2026, 3, 10), 95.0, "mg/dL", "< 100", RangeType.UPPER_ONLY, ResultStatus.NORMAL, None, 100.0)
    gl_prof = ProfileSummaryContext(
        times_seen=1,
        times_abnormal=0,
        baseline_value_canonical=95.0,
        current_status=ResultStatus.NORMAL,
        streak_length=0,
        first_abnormal_date=None,
        last_abnormal_date=None,
        last_report_id=2,
        watch_state="normal",
    )

    return ReportExplanationContext(
        user_id="u1",
        tests=[
            ExplanationTestContext(
                test_id="CBC_HEMOGLOBIN",
                display_name="Hemoglobin",
                observations=[hb_obs1, hb_obs2],
                transitions=[hb_tr],
                profile=hb_prof,
            ),
            ExplanationTestContext(
                test_id="GLUCOSE_FASTING",
                display_name="Fasting Glucose",
                observations=[gl_obs],
                transitions=[],
                profile=gl_prof,
            ),
        ],
    )


def _validate_hb(narrative: str, gl_narrative: str = "Fasting Glucose is 95 mg/dL, within range."):
    """Validate a Hemoglobin narrative alongside a valid Glucose narrative."""
    resp = ExplanationResponse(
        findings=[
            ExplanationFinding(test_id="CBC_HEMOGLOBIN", narrative=narrative),
            ExplanationFinding(test_id="GLUCOSE_FASTING", narrative=gl_narrative),
        ]
    )
    return validate_explanation_claims(resp, _hb_glucose_context())


def test_numeric_and_unit_validation() -> None:
    """Valid measurements, changes, formatting (12 vs 12.0), and unit casing pass; wrong/cross-test block."""
    ok = _validate_hb("Hemoglobin increased by 1.2 g/dL, reaching 12.5 g/dl against 12 - 16 g/dL.")
    assert ok.is_valid is True
    assert ok.requires_retry is False

    wrong_val = _validate_hb("Hemoglobin is 18.0 g/dL.")
    assert wrong_val.is_valid is False
    assert wrong_val.requires_retry is True

    wrong_change = _validate_hb("Hemoglobin increased by 3.5 g/dL.")
    assert wrong_change.is_valid is False

    cross_test = _validate_hb("Hemoglobin is 95 mg/dL.")
    assert cross_test.is_valid is False
    assert any("Fasting Glucose" in msg for msg in cross_test.retry_feedback)

    bare_num = _validate_hb("Hemoglobin had 999 noted.")
    assert bare_num.is_valid is True
    assert bare_num.status == ValidationStatus.VALID_WITH_WARNINGS


def test_date_and_reference_range_validation() -> None:
    """ISO/written dates and stored ranges pass; wrong, invented, or cross-test dates/ranges block."""
    ok = _validate_hb("On 2026-01-10 and 10 March 2026, the range was 12.0 - 16.0 g/dL.")
    assert ok.is_valid is True

    bad_date = _validate_hb("On 2024-05-01, Hemoglobin was 12.5 g/dL.")
    assert bad_date.is_valid is False

    amb_date = _validate_hb("On 03/04/2026, Hemoglobin was 12.5 g/dL.")
    assert amb_date.status == ValidationStatus.VALID_WITH_WARNINGS

    cross_range = _validate_hb("Hemoglobin range is < 100 g/dL.")
    assert cross_range.is_valid is False

    boundary_phrase = _validate_hb("Earlier Hemoglobin was below the laboratory's lower limit.")
    assert boundary_phrase.is_valid is True


def test_missing_range_does_not_allow_invented_range() -> None:
    """A test with missing reference range blocks any numeric range claim."""
    ctx = ReportExplanationContext(
        user_id="u1",
        tests=[
            ExplanationTestContext(
                test_id="CBC_HEMOGLOBIN",
                display_name="Hemoglobin",
                observations=[_obs(1, datetime.date(2026, 1, 10), 14.0, "g/dL", "", RangeType.MISSING, ResultStatus.UNKNOWN)],
            )
        ],
    )
    resp = ExplanationResponse(
        findings=[ExplanationFinding(test_id="CBC_HEMOGLOBIN", narrative="Range is 12 - 16 g/dL and status is NORMAL.")]
    )
    res = validate_explanation_claims(resp, ctx)
    assert res.is_valid is False
    assert len([i for i in res.issues if i.severity == IssueSeverity.BLOCK]) >= 2


def test_status_trend_and_persistence_validation() -> None:
    """Accurate status/trend/count pass; wrong direction, unsupported streak, or wrong count block."""
    ok = _validate_hb("Hemoglobin was LOW, increased, and returned to normal; 1 abnormal result.")
    assert ok.is_valid is True

    wrong_status = _validate_hb("Hemoglobin was HIGH.")
    assert wrong_status.is_valid is False

    wrong_dir = _validate_hb("Hemoglobin decreased.")
    assert wrong_dir.is_valid is False

    bad_persist = _validate_hb("Hemoglobin remained elevated for three consecutive reports.")
    assert bad_persist.is_valid is False


def test_safety_language_and_structural_checks() -> None:
    """Diagnosis/medication/supplement/treatment block; benign prose passes; missing/duplicate IDs block."""
    for bad_text in (
        "You are diagnosed with anemia.",
        "Take metformin daily.",
        "Start iron tablets.",
        "Begin treatment immediately.",
    ):
        res = _validate_hb(bad_text)
        assert res.is_valid is False

    benign = _validate_hb("This laboratory blood test measures Hemoglobin.")
    assert benign.is_valid is True

    missing = ExplanationResponse(
        findings=[ExplanationFinding(test_id="CBC_HEMOGLOBIN", narrative="Hemoglobin is 12.5 g/dL.")]
    )
    res_missing = validate_explanation_claims(missing, _hb_glucose_context())
    assert res_missing.is_valid is False
    assert res_missing.requires_retry is True

    dup = ExplanationResponse(
        findings=[
            ExplanationFinding(test_id="CBC_HEMOGLOBIN", narrative="Hemoglobin is 12.5 g/dL."),
            ExplanationFinding(test_id="CBC_HEMOGLOBIN", narrative="Hemoglobin is 11.3 g/dL."),
            ExplanationFinding(test_id="GLUCOSE_FASTING", narrative="Fasting Glucose is 95 mg/dL."),
        ]
    )
    res_dup = validate_explanation_claims(dup, _hb_glucose_context())
    assert res_dup.is_valid is False

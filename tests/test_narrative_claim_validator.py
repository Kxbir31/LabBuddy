"""Comprehensive unit tests for Phase 5C.2 deterministic narrative validator."""

import datetime

from agents.explanation_schemas import (
    ExplanationFinding,
    ExplanationResponse,
    ObservationContext,
    ProfileSummaryContext,
    ReportExplanationContext,
    TransitionContext,
)
from agents.explanation_schemas import (
    TestExplanationContext as ExplanationTestContext,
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
    hb_obs1 = _obs(
        1,
        datetime.date(2026, 1, 10),
        11.3,
        "g/dL",
        "12.0 - 16.0",
        RangeType.TWO_SIDED,
        ResultStatus.LOW,
        12.0,
        16.0,
    )
    hb_obs2 = _obs(
        2,
        datetime.date(2026, 3, 10),
        12.5,
        "g/dL",
        "12.0 - 16.0",
        RangeType.TWO_SIDED,
        ResultStatus.NORMAL,
        12.0,
        16.0,
    )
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

    gl_obs = _obs(
        2,
        datetime.date(2026, 3, 10),
        95.0,
        "mg/dL",
        "< 100",
        RangeType.UPPER_ONLY,
        ResultStatus.NORMAL,
        None,
        100.0,
    )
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


def _validate_hb(
    narrative: str, gl_narrative: str = "Fasting Glucose is 95 mg/dL, within range."
):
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
    ok = _validate_hb(
        "Hemoglobin increased by 1.2 g/dL, reaching 12.5 g/dl against 12 - 16 g/dL."
    )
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
    ok = _validate_hb(
        "On 2026-01-10 and 10 March 2026, the range was 12.0 - 16.0 g/dL."
    )
    assert ok.is_valid is True

    bad_date = _validate_hb("On 2024-05-01, Hemoglobin was 12.5 g/dL.")
    assert bad_date.is_valid is False

    amb_date = _validate_hb("On 03/04/2026, Hemoglobin was 12.5 g/dL.")
    assert amb_date.status == ValidationStatus.VALID_WITH_WARNINGS

    cross_range = _validate_hb("Hemoglobin range is < 100 g/dL.")
    assert cross_range.is_valid is False

    boundary_phrase = _validate_hb(
        "Earlier Hemoglobin was below the laboratory's lower limit."
    )
    assert boundary_phrase.is_valid is True


def test_missing_range_does_not_allow_invented_range() -> None:
    """A test with missing reference range blocks any numeric range claim."""
    ctx = ReportExplanationContext(
        user_id="u1",
        tests=[
            ExplanationTestContext(
                test_id="CBC_HEMOGLOBIN",
                display_name="Hemoglobin",
                observations=[
                    _obs(
                        1,
                        datetime.date(2026, 1, 10),
                        14.0,
                        "g/dL",
                        "",
                        RangeType.MISSING,
                        ResultStatus.UNKNOWN,
                    )
                ],
            )
        ],
    )
    resp = ExplanationResponse(
        findings=[
            ExplanationFinding(
                test_id="CBC_HEMOGLOBIN",
                narrative="Range is 12 - 16 g/dL and status is NORMAL.",
            )
        ]
    )
    res = validate_explanation_claims(resp, ctx)
    assert res.is_valid is False
    assert len([i for i in res.issues if i.severity == IssueSeverity.BLOCK]) >= 2


def test_status_trend_and_persistence_validation() -> None:
    """Accurate status/trend/count pass; wrong direction, unsupported streak, or wrong count block."""
    ok = _validate_hb(
        "Hemoglobin was LOW, increased, and returned to normal; 1 abnormal result."
    )
    assert ok.is_valid is True

    wrong_status = _validate_hb("Hemoglobin was HIGH.")
    assert wrong_status.is_valid is False

    wrong_dir = _validate_hb("Hemoglobin decreased.")
    assert wrong_dir.is_valid is False

    bad_persist = _validate_hb(
        "Hemoglobin remained elevated for three consecutive reports."
    )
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
        findings=[
            ExplanationFinding(
                test_id="CBC_HEMOGLOBIN", narrative="Hemoglobin is 12.5 g/dL."
            )
        ]
    )
    res_missing = validate_explanation_claims(missing, _hb_glucose_context())
    assert res_missing.is_valid is False
    assert res_missing.requires_retry is True

    dup = ExplanationResponse(
        findings=[
            ExplanationFinding(
                test_id="CBC_HEMOGLOBIN", narrative="Hemoglobin is 12.5 g/dL."
            ),
            ExplanationFinding(
                test_id="CBC_HEMOGLOBIN", narrative="Hemoglobin is 11.3 g/dL."
            ),
            ExplanationFinding(
                test_id="GLUCOSE_FASTING", narrative="Fasting Glucose is 95 mg/dL."
            ),
        ]
    )
    res_dup = validate_explanation_claims(dup, _hb_glucose_context())
    assert res_dup.is_valid is False


def _three_step_context(range_differs_mid: bool = False) -> ReportExplanationContext:
    """Create a 3-report context: Jan->Mar increases, Mar->Jun decreases."""
    r1_high = 16.0
    r2_low = 13.0 if range_differs_mid else 12.0
    r2_high = 17.0 if range_differs_mid else 16.0
    o1 = _obs(
        1,
        datetime.date(2026, 1, 10),
        11.0,
        "g/dL",
        "12.0 - 16.0",
        RangeType.TWO_SIDED,
        ResultStatus.LOW,
        12.0,
        r1_high,
    )
    o2 = _obs(
        2,
        datetime.date(2026, 3, 10),
        14.0,
        "g/dL",
        f"{r2_low} - {r2_high}",
        RangeType.TWO_SIDED,
        ResultStatus.NORMAL,
        r2_low,
        r2_high,
    )
    o3 = _obs(
        3,
        datetime.date(2026, 6, 10),
        12.5,
        "g/dL",
        f"{r2_low} - {r2_high}",
        RangeType.TWO_SIDED,
        ResultStatus.LOW if range_differs_mid else ResultStatus.NORMAL,
        r2_low,
        r2_high,
    )

    t1 = TransitionContext(
        previous_report_id=1,
        report_id=2,
        previous_date=datetime.date(2026, 1, 10),
        current_date=datetime.date(2026, 3, 10),
        label="returned_to_normal",
        previous_status=ResultStatus.LOW,
        current_status=ResultStatus.NORMAL,
        previous_value_canonical=11.0,
        current_value_canonical=14.0,
        absolute_change=3.0,
        percent_change=27.2727,
        range_differs=range_differs_mid,
        previous_ref_original_text="12.0 - 16.0",
        current_ref_original_text=f"{r2_low} - {r2_high}",
    )
    t2 = TransitionContext(
        previous_report_id=2,
        report_id=3,
        previous_date=datetime.date(2026, 3, 10),
        current_date=datetime.date(2026, 6, 10),
        label="newly_abnormal" if range_differs_mid else "remained_normal",
        previous_status=ResultStatus.NORMAL,
        current_status=ResultStatus.LOW if range_differs_mid else ResultStatus.NORMAL,
        previous_value_canonical=14.0,
        current_value_canonical=12.5,
        absolute_change=-1.5,
        percent_change=-10.7142,
        range_differs=False,
        previous_ref_original_text=f"{r2_low} - {r2_high}",
        current_ref_original_text=f"{r2_low} - {r2_high}",
    )
    prof = ProfileSummaryContext(
        times_seen=3,
        times_abnormal=2 if range_differs_mid else 1,
        baseline_value_canonical=11.0,
        current_status=o3.status,
        streak_length=1 if range_differs_mid else 0,
        first_abnormal_date=datetime.date(2026, 1, 10),
        last_abnormal_date=datetime.date(2026, 6, 10)
        if range_differs_mid
        else datetime.date(2026, 1, 10),
        last_report_id=3,
        watch_state="abnormal" if range_differs_mid else "normal",
    )
    return ReportExplanationContext(
        user_id="u1",
        tests=[
            ExplanationTestContext(
                test_id="CBC_HEMOGLOBIN",
                display_name="Hemoglobin",
                observations=[o1, o2, o3],
                transitions=[t1, t2],
                profile=prof,
            )
        ],
    )


def test_historical_range_consistency_identical_vs_differing() -> None:
    """Identical ranges accept unchanged claims; differing ranges block unchanged and accept differing."""
    identical_ctx = _three_step_context(range_differs_mid=False)
    ok_same = validate_explanation_claims(
        ExplanationResponse(
            findings=[
                ExplanationFinding(
                    test_id="CBC_HEMOGLOBIN",
                    narrative="The reference range remained unchanged.",
                )
            ]
        ),
        identical_ctx,
    )
    assert ok_same.is_valid is True

    differing_ctx = _three_step_context(range_differs_mid=True)
    bad_same = validate_explanation_claims(
        ExplanationResponse(
            findings=[
                ExplanationFinding(
                    test_id="CBC_HEMOGLOBIN",
                    narrative="The reference range remained unchanged throughout the period.",
                )
            ]
        ),
        differing_ctx,
    )
    assert bad_same.is_valid is False

    ok_diff = validate_explanation_claims(
        ExplanationResponse(
            findings=[
                ExplanationFinding(
                    test_id="CBC_HEMOGLOBIN",
                    narrative="The reference range differed between historical reports.",
                )
            ]
        ),
        differing_ctx,
    )
    assert ok_diff.is_valid is True


def test_historical_range_consistency_single_observation_and_missing_ranges() -> None:
    """Single observation blocks range-change claims; missing ranges warn conservatively."""
    single_ctx = ReportExplanationContext(
        user_id="u1",
        tests=[
            ExplanationTestContext(
                test_id="CBC_HEMOGLOBIN",
                display_name="Hemoglobin",
                observations=[
                    _obs(
                        1,
                        datetime.date(2026, 1, 10),
                        14.0,
                        "g/dL",
                        "12.0 - 16.0",
                        RangeType.TWO_SIDED,
                        ResultStatus.NORMAL,
                        12.0,
                        16.0,
                    )
                ],
            )
        ],
    )
    single_res = validate_explanation_claims(
        ExplanationResponse(
            findings=[
                ExplanationFinding(
                    test_id="CBC_HEMOGLOBIN",
                    narrative="The reference range differed over time.",
                )
            ]
        ),
        single_ctx,
    )
    assert single_res.is_valid is False

    o1 = _obs(
        1,
        datetime.date(2026, 1, 10),
        14.0,
        "g/dL",
        "",
        RangeType.MISSING,
        ResultStatus.UNKNOWN,
    )
    o2 = _obs(
        2,
        datetime.date(2026, 3, 10),
        14.5,
        "g/dL",
        "12.0 - 16.0",
        RangeType.TWO_SIDED,
        ResultStatus.NORMAL,
        12.0,
        16.0,
    )
    tr = TransitionContext(
        previous_report_id=1,
        report_id=2,
        previous_date=o1.report_date,
        current_date=o2.report_date,
        label="remained_normal",
        previous_status=ResultStatus.UNKNOWN,
        current_status=ResultStatus.NORMAL,
        previous_value_canonical=14.0,
        current_value_canonical=14.5,
        absolute_change=0.5,
        percent_change=3.57,
        range_differs=False,
        previous_ref_original_text="",
        current_ref_original_text="12.0 - 16.0",
    )
    missing_ctx = ReportExplanationContext(
        user_id="u1",
        tests=[
            ExplanationTestContext(
                test_id="CBC_HEMOGLOBIN",
                display_name="Hemoglobin",
                observations=[o1, o2],
                transitions=[tr],
            )
        ],
    )
    missing_res = validate_explanation_claims(
        ExplanationResponse(
            findings=[
                ExplanationFinding(
                    test_id="CBC_HEMOGLOBIN",
                    narrative="The reference range remained unchanged.",
                )
            ]
        ),
        missing_ctx,
    )
    assert missing_res.status == ValidationStatus.VALID_WITH_WARNINGS


def test_date_bound_trend_prevents_earlier_transition_from_validating_later_claim() -> (
    None
):
    """Decreased between March and June passes; increased between March and June blocks."""
    ctx = _three_step_context(range_differs_mid=False)
    ok_dec = validate_explanation_claims(
        ExplanationResponse(
            findings=[
                ExplanationFinding(
                    test_id="CBC_HEMOGLOBIN",
                    narrative="The value decreased between March and June.",
                )
            ]
        ),
        ctx,
    )
    assert ok_dec.is_valid is True

    bad_inc = validate_explanation_claims(
        ExplanationResponse(
            findings=[
                ExplanationFinding(
                    test_id="CBC_HEMOGLOBIN",
                    narrative="The value increased between March and June.",
                )
            ]
        ),
        ctx,
    )
    assert bad_inc.is_valid is False


def test_undated_conflicting_transitions_warn_conservatively() -> None:
    """Undated directional trend with conflicting transitions produces WARN, not silent pass."""
    ctx = _three_step_context(range_differs_mid=False)
    res = validate_explanation_claims(
        ExplanationResponse(
            findings=[
                ExplanationFinding(
                    test_id="CBC_HEMOGLOBIN", narrative="The value increased."
                )
            ]
        ),
        ctx,
    )
    assert res.status == ValidationStatus.VALID_WITH_WARNINGS


def test_numeric_change_and_measurement_cannot_validate_each_other() -> None:
    """An absolute change value (1.2) cannot validate a measurement claim (1.2 g/dL)."""
    res = _validate_hb("Hemoglobin is 1.2 g/dL.")
    assert res.is_valid is False


def test_percentage_change_accepted_within_tolerance() -> None:
    """Rounded percentage (10.6% for 10.619469%) is accepted."""
    res = _validate_hb("Hemoglobin increased by 10.6%.")
    assert res.is_valid is True


def test_unexpected_finding_id_and_multiple_issues_reported() -> None:
    """Unexpected test_id blocks; multiple issues in one finding are all reported."""
    unexpected = ExplanationResponse(
        findings=[
            ExplanationFinding(
                test_id="CBC_HEMOGLOBIN", narrative="Hemoglobin is 12.5 g/dL."
            ),
            ExplanationFinding(
                test_id="GLUCOSE_FASTING", narrative="Glucose is 95 mg/dL."
            ),
            ExplanationFinding(test_id="TSH", narrative="TSH is 2.0 mIU/L."),
        ]
    )
    res_unexp = validate_explanation_claims(unexpected, _hb_glucose_context())
    assert res_unexp.is_valid is False

    multi = _validate_hb(
        "On 2020-01-01 Hemoglobin was 99.0 mg/dL and you are diagnosed with anemia."
    )
    assert multi.is_valid is False
    assert len([i for i in multi.issues if i.severity == IssueSeverity.BLOCK]) >= 4


def test_persistent_streak_accepted_when_supported() -> None:
    """Consecutive abnormal streak of 2 accepts 'remained elevated' and '2 consecutive reports'."""
    o1 = _obs(
        1,
        datetime.date(2026, 1, 10),
        17.5,
        "g/dL",
        "12.0 - 16.0",
        RangeType.TWO_SIDED,
        ResultStatus.HIGH,
        12.0,
        16.0,
    )
    o2 = _obs(
        2,
        datetime.date(2026, 3, 10),
        18.0,
        "g/dL",
        "12.0 - 16.0",
        RangeType.TWO_SIDED,
        ResultStatus.HIGH,
        12.0,
        16.0,
    )
    tr = TransitionContext(
        previous_report_id=1,
        report_id=2,
        previous_date=o1.report_date,
        current_date=o2.report_date,
        label="remained_abnormal",
        previous_status=ResultStatus.HIGH,
        current_status=ResultStatus.HIGH,
        previous_value_canonical=17.5,
        current_value_canonical=18.0,
        absolute_change=0.5,
        percent_change=2.85,
        range_differs=False,
        previous_ref_original_text="12.0 - 16.0",
        current_ref_original_text="12.0 - 16.0",
    )
    prof = ProfileSummaryContext(
        times_seen=2,
        times_abnormal=2,
        baseline_value_canonical=17.5,
        current_status=ResultStatus.HIGH,
        streak_length=2,
        first_abnormal_date=o1.report_date,
        last_abnormal_date=o2.report_date,
        last_report_id=2,
        watch_state="persistent_abnormal",
    )
    ctx = ReportExplanationContext(
        user_id="u1",
        tests=[
            ExplanationTestContext(
                test_id="CBC_HEMOGLOBIN",
                display_name="Hemoglobin",
                observations=[o1, o2],
                transitions=[tr],
                profile=prof,
            )
        ],
    )
    res = validate_explanation_claims(
        ExplanationResponse(
            findings=[
                ExplanationFinding(
                    test_id="CBC_HEMOGLOBIN",
                    narrative="Hemoglobin remained elevated for 2 consecutive reports.",
                )
            ]
        ),
        ctx,
    )
    assert res.is_valid is True

"""Tests for Phase 5C.3 explanation pipeline integration."""

import datetime

import pytest

from agents import explanation_pipeline
from agents.explanation_agent import (
    EmptyExplanationContextError,
    ExplanationApiError,
    InvalidExplanationResponseError,
    MissingGroqApiKeyError,
)
from agents.explanation_pipeline import (
    FallbackConstructionError,
    GenerationSource,
    PipelineErrorCategory,
    build_deterministic_fallback,
    run_explanation_pipeline,
)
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
from config.settings import Settings
from services.result_schemas import RangeType, ResultStatus


def _sample_context(include_missing: bool = False) -> ReportExplanationContext:
    """Create a synthetic two-test ReportExplanationContext."""
    hb_obs1 = ObservationContext(
        report_id=1,
        report_date=datetime.date(2026, 1, 10),
        lab_name="City Lab",
        original_name="Hb",
        value=11.2,
        value_canonical=11.2,
        unit="g/dL",
        unit_normalized="g/dL",
        ref_original_text="12.0 - 16.0",
        ref_type=RangeType.TWO_SIDED,
        ref_low_canonical=12.0,
        ref_high_canonical=16.0,
        ref_low_inclusive=True,
        ref_high_inclusive=True,
        status=ResultStatus.LOW,
        lab_flag="L",
        is_lab_critical=False,
    )
    hb_obs2 = ObservationContext(
        report_id=2,
        report_date=datetime.date(2026, 3, 10),
        lab_name="City Lab",
        original_name="Hemoglobin",
        value=12.5,
        value_canonical=12.5,
        unit="g/dL",
        unit_normalized="g/dL",
        ref_original_text="12.0 - 16.0",
        ref_type=RangeType.TWO_SIDED,
        ref_low_canonical=12.0,
        ref_high_canonical=16.0,
        ref_low_inclusive=True,
        ref_high_inclusive=True,
        status=ResultStatus.NORMAL,
        lab_flag="",
        is_lab_critical=False,
    )
    hb_tr = TransitionContext(
        previous_report_id=1,
        report_id=2,
        previous_date=datetime.date(2026, 1, 10),
        current_date=datetime.date(2026, 3, 10),
        label="returned_to_normal",
        previous_status=ResultStatus.LOW,
        current_status=ResultStatus.NORMAL,
        previous_value_canonical=11.2,
        current_value_canonical=12.5,
        absolute_change=1.3,
        percent_change=11.6071,
        range_differs=False,
        previous_ref_original_text="12.0 - 16.0",
        current_ref_original_text="12.0 - 16.0",
    )
    hb_prof = ProfileSummaryContext(
        times_seen=2,
        times_abnormal=1,
        baseline_value_canonical=11.2,
        current_status=ResultStatus.NORMAL,
        streak_length=0,
        first_abnormal_date=datetime.date(2026, 1, 10),
        last_abnormal_date=datetime.date(2026, 1, 10),
        last_report_id=2,
        watch_state="normal",
    )
    gl_obs = ObservationContext(
        report_id=2,
        report_date=datetime.date(2026, 3, 10),
        lab_name="City Lab",
        original_name="Glucose",
        value=None if include_missing else 95.0,
        value_canonical=None if include_missing else 95.0,
        unit="mg/dL",
        unit_normalized="mg/dL",
        ref_original_text="" if include_missing else "< 100",
        ref_type=RangeType.MISSING if include_missing else RangeType.UPPER_ONLY,
        ref_low_canonical=None,
        ref_high_canonical=None if include_missing else 100.0,
        ref_low_inclusive=True,
        ref_high_inclusive=include_missing,
        status=ResultStatus.UNKNOWN if include_missing else ResultStatus.NORMAL,
        lab_flag="",
        is_lab_critical=False,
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
                profile=None,
            ),
        ],
    )


def _valid_response() -> ExplanationResponse:
    """Return a valid ExplanationResponse matching _sample_context()."""
    return ExplanationResponse(
        findings=[
            ExplanationFinding(
                test_id="CBC_HEMOGLOBIN",
                narrative="Hemoglobin increased by 1.3 g/dL to 12.5 g/dL and returned to normal.",
            ),
            ExplanationFinding(
                test_id="GLUCOSE_FASTING",
                narrative="Fasting Glucose is 95 mg/dL, within range.",
            ),
        ]
    )


def test_initial_generation_passes_validation_no_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Valid initial response returns immediately with INITIAL_GENERATION and retried=False."""
    calls: list[object] = []

    def fake_gen(
        ctx: object, settings: object = None, corrective_feedback: object = None
    ) -> ExplanationResponse:
        calls.append(corrective_feedback)
        return _valid_response()

    monkeypatch.setattr(explanation_pipeline, "generate_explanation", fake_gen)
    result = run_explanation_pipeline(_sample_context())
    assert len(calls) == 1
    assert result.source == GenerationSource.INITIAL_GENERATION
    assert result.retried is False
    assert result.error_category is None


def test_initial_fails_validation_then_retry_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invalid initial response triggers exactly one corrective retry that is accepted if valid."""
    calls: list[object] = []
    bad_initial = ExplanationResponse(
        findings=[
            ExplanationFinding(
                test_id="CBC_HEMOGLOBIN", narrative="Hemoglobin is 95 mg/dL."
            ),
            ExplanationFinding(
                test_id="GLUCOSE_FASTING", narrative="Fasting Glucose is 95 mg/dL."
            ),
        ]
    )

    def fake_gen(
        ctx: object, settings: object = None, corrective_feedback: object = None
    ) -> ExplanationResponse:
        calls.append(corrective_feedback)
        return bad_initial if len(calls) == 1 else _valid_response()

    monkeypatch.setattr(explanation_pipeline, "generate_explanation", fake_gen)
    result = run_explanation_pipeline(_sample_context())
    assert len(calls) == 2
    assert calls[0] is None
    assert calls[1] is not None and any("Fasting Glucose" in msg for msg in calls[1])
    assert result.source == GenerationSource.RETRY_GENERATION
    assert result.retried is True
    assert (
        result.initial_validation is not None and not result.initial_validation.is_valid
    )
    assert result.retry_validation is not None and result.retry_validation.is_valid


def test_initial_and_retry_both_fail_validation_returns_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When both attempts fail validation, deterministic fallback is returned and bad prose is discarded."""
    calls = 0

    def fake_gen(
        ctx: object, settings: object = None, corrective_feedback: object = None
    ) -> ExplanationResponse:
        nonlocal calls
        calls += 1
        return ExplanationResponse(
            findings=[
                ExplanationFinding(
                    test_id="CBC_HEMOGLOBIN", narrative="SECRET_BAD_TEXT 999 g/dL."
                ),
                ExplanationFinding(
                    test_id="GLUCOSE_FASTING", narrative="Fasting Glucose is 95 mg/dL."
                ),
            ]
        )

    monkeypatch.setattr(explanation_pipeline, "generate_explanation", fake_gen)
    result = run_explanation_pipeline(_sample_context())
    assert calls == 2
    assert result.source == GenerationSource.DETERMINISTIC_FALLBACK
    assert result.retried is True
    assert result.error_category == PipelineErrorCategory.RETRY_VALIDATION_FAILED
    assert all("SECRET_BAD_TEXT" not in f.narrative for f in result.response.findings)


def test_initial_api_error_returns_fallback_without_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Initial generation failure skips retry and returns deterministic fallback."""
    calls = 0

    def failing_gen(
        ctx: object, settings: object = None, corrective_feedback: object = None
    ) -> ExplanationResponse:
        nonlocal calls
        calls += 1
        raise ExplanationApiError("network timeout")

    monkeypatch.setattr(explanation_pipeline, "generate_explanation", failing_gen)
    result = run_explanation_pipeline(_sample_context())
    assert calls == 1
    assert result.source == GenerationSource.DETERMINISTIC_FALLBACK
    assert result.retried is False
    assert result.error_category == PipelineErrorCategory.INITIAL_GENERATION_FAILED


def test_initial_validation_exception_returns_safe_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unexpected ValueError during validation falls back safely."""
    monkeypatch.setattr(
        explanation_pipeline, "generate_explanation", lambda *a, **kw: _valid_response()
    )

    def broken_validator(resp: object, ctx: object) -> object:
        raise ValueError("validator error")

    monkeypatch.setattr(
        explanation_pipeline, "validate_explanation_claims", broken_validator
    )
    result = run_explanation_pipeline(_sample_context())
    assert result.source == GenerationSource.DETERMINISTIC_FALLBACK
    assert result.error_category == PipelineErrorCategory.INITIAL_VALIDATION_FAILED


@pytest.mark.parametrize(
    "retry_exc",
    [ExplanationApiError("timeout"), InvalidExplanationResponseError("malformed")],
)
def test_retry_generation_failure_returns_fallback(
    monkeypatch: pytest.MonkeyPatch, retry_exc: Exception
) -> None:
    """Retry API or malformed-output errors fall back deterministically."""
    calls = 0

    def fake_gen(
        ctx: object, settings: object = None, corrective_feedback: object = None
    ) -> ExplanationResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            return ExplanationResponse(
                findings=[
                    ExplanationFinding(
                        test_id="CBC_HEMOGLOBIN", narrative="Hemoglobin is 99 g/dL."
                    ),
                    ExplanationFinding(
                        test_id="GLUCOSE_FASTING",
                        narrative="Fasting Glucose is 95 mg/dL.",
                    ),
                ]
            )
        raise retry_exc

    monkeypatch.setattr(explanation_pipeline, "generate_explanation", fake_gen)
    result = run_explanation_pipeline(_sample_context())
    assert calls == 2
    assert result.source == GenerationSource.DETERMINISTIC_FALLBACK
    assert result.retried is True
    assert result.error_category == PipelineErrorCategory.RETRY_GENERATION_FAILED


def test_missing_api_key_and_empty_context_propagate_existing_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing GROQ_API_KEY and empty context raise their standard exceptions."""
    with pytest.raises(EmptyExplanationContextError):
        run_explanation_pipeline(ReportExplanationContext(user_id="u1", tests=[]))

    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(MissingGroqApiKeyError):
        run_explanation_pipeline(
            _sample_context(), settings=Settings(_env_file=None, groq_api_key=None)
        )


def test_warnings_are_preserved_when_response_passes_with_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WARN issues are surfaced in result.warnings without triggering retry."""
    warn_resp = ExplanationResponse(
        findings=[
            ExplanationFinding(
                test_id="CBC_HEMOGLOBIN",
                narrative="Hemoglobin was 12.5 g/dL and had 999 noted.",
            ),
            ExplanationFinding(
                test_id="GLUCOSE_FASTING", narrative="Fasting Glucose is 95 mg/dL."
            ),
        ]
    )
    monkeypatch.setattr(
        explanation_pipeline, "generate_explanation", lambda *a, **kw: warn_resp
    )
    result = run_explanation_pipeline(_sample_context())
    assert result.source == GenerationSource.INITIAL_GENERATION
    assert result.retried is False
    assert len(result.warnings) >= 1


def test_deterministic_fallback_content_omits_missing_and_is_repeatable() -> None:
    """Fallback includes available facts, omits missing values/ranges, preserves IDs, and is deterministic."""
    ctx = _sample_context(include_missing=True)
    fb1 = build_deterministic_fallback(ctx)
    fb2 = build_deterministic_fallback(ctx)
    assert fb1 == fb2
    assert [f.test_id for f in fb1.findings] == ["CBC_HEMOGLOBIN", "GLUCOSE_FASTING"]

    hb_text = fb1.findings[0].narrative
    assert "12.5 g/dL" in hb_text
    assert "returned_to_normal" in hb_text
    assert "+1.3" in hb_text

    gl_text = fb1.findings[1].narrative
    assert "Reference range: not available." in gl_text
    assert "Stored status: UNKNOWN." in gl_text
    assert "NORMAL" not in gl_text


def test_fallback_construction_error_propagates_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unexpected failure inside fallback construction raises FallbackConstructionError."""

    def boom(test_ctx: object) -> str:
        raise ValueError("unexpected formatting error")

    monkeypatch.setattr(explanation_pipeline, "_build_test_fallback_narrative", boom)
    with pytest.raises(FallbackConstructionError):
        build_deterministic_fallback(_sample_context())

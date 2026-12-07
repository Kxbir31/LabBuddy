"""Tests for Phase 5B ADK explanation agent integration (no live API calls)."""

import datetime
import json

import pytest

from agents import explanation_agent
from agents.explanation_agent import (
    OUTPUT_KEY,
    EmptyExplanationContextError,
    ExplanationApiError,
    InvalidExplanationResponseError,
    MissingGroqApiKeyError,
    build_explanation_agent,
    build_explanation_workflow,
    generate_explanation,
    serialize_explanation_context,
    validate_explanation_response,
)
from agents.explanation_schemas import (
    ExplanationResponse,
    ObservationContext,
    ReportExplanationContext,
)
from agents.explanation_schemas import (
    TestExplanationContext as ExplanationTestContext,
)
from config.settings import Settings
from services.result_schemas import RangeType, ResultStatus


def _sample_context(test_ids: list[str] | None = None) -> ReportExplanationContext:
    """Build a minimal ReportExplanationContext without any database."""
    ids = test_ids if test_ids is not None else ["CBC_HEMOGLOBIN"]
    tests = [
        ExplanationTestContext(
            test_id=tid,
            display_name=tid,
            observations=[
                ObservationContext(
                    report_id=1,
                    report_date=datetime.date(2026, 1, 10),
                    lab_name="City Lab",
                    original_name=tid,
                    value=14.0,
                    value_canonical=14.0,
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
            ],
        )
        for tid in ids
    ]
    return ReportExplanationContext(user_id="u1", tests=tests)


def test_agent_and_workflow_configuration_reuse_project_settings() -> None:
    """Agent uses configured Groq model, ExplanationResponse schema, and output_key."""
    settings = Settings(_env_file=None)
    agent = build_explanation_agent(model_name=settings.model_name)
    assert agent.model.model == settings.model_name
    assert agent.output_schema is ExplanationResponse
    assert agent.output_key == OUTPUT_KEY

    workflow = build_explanation_workflow(model_name=settings.model_name)
    node_names = [node.name for node in workflow.graph.nodes]
    assert node_names == ["__START__", "explanation_agent"]


def test_serialize_context_produces_json_and_rejects_empty() -> None:
    """Valid context serializes to JSON; empty context raises EmptyExplanationContextError."""
    serialized = serialize_explanation_context(_sample_context())
    parsed = json.loads(serialized)
    assert parsed["user_id"] == "u1"
    assert parsed["tests"][0]["test_id"] == "CBC_HEMOGLOBIN"

    empty = ReportExplanationContext(user_id="u1", tests=[])
    with pytest.raises(EmptyExplanationContextError):
        serialize_explanation_context(empty)


def test_validate_explanation_response_valid_and_preserves_mapping() -> None:
    """Valid dict or JSON output parses cleanly and keeps test_id -> narrative mapping."""
    raw = {
        "findings": [
            {"test_id": "CBC_HEMOGLOBIN", "narrative": "Hemoglobin is within range."},
            {"test_id": "CBC_WBC", "narrative": "WBC count is within range."},
        ]
    }
    response = validate_explanation_response(raw, ["CBC_HEMOGLOBIN", "CBC_WBC"])
    by_id = {f.test_id: f.narrative for f in response.findings}
    assert by_id["CBC_HEMOGLOBIN"] == "Hemoglobin is within range."
    assert by_id["CBC_WBC"] == "WBC count is within range."


@pytest.mark.parametrize(
    "bad_raw",
    [
        None,
        "not json",
        {"findings": [{"test_id": "CBC_HEMOGLOBIN", "narrative": ""}]},
        {"findings": [{"test_id": " ", "narrative": "Valid text."}]},
        {
            "findings": [
                {"test_id": "CBC_HEMOGLOBIN", "narrative": "Ok.", "value": 14.0}
            ]
        },
        {
            "findings": [
                {"test_id": "CBC_HEMOGLOBIN", "narrative": "Ok."},
                {"test_id": "CBC_HEMOGLOBIN", "narrative": "Dup."},
            ]
        },
        {"findings": [{"test_id": "CBC_WBC", "narrative": "Wrong test."}]},
        {"findings": []},
    ],
)
def test_validate_explanation_response_rejects_invalid_outputs(bad_raw: object) -> None:
    """Missing, malformed, extra-field, duplicate, or mismatched outputs raise."""
    with pytest.raises(InvalidExplanationResponseError):
        validate_explanation_response(bad_raw, ["CBC_HEMOGLOBIN"])


def test_generate_explanation_missing_api_key_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing GROQ_API_KEY raises MissingGroqApiKeyError before any model call."""
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    settings = Settings(_env_file=None, groq_api_key=None)
    with pytest.raises(MissingGroqApiKeyError):
        generate_explanation(_sample_context(), settings=settings)


def test_generate_explanation_wraps_model_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Model/runner errors raise ExplanationApiError."""

    async def failing_runner(workflow: object, prompt: str) -> object:
        raise RuntimeError("simulated transport failure")

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", failing_runner)
    settings = Settings(_env_file=None, groq_api_key="test-key-not-used")
    with pytest.raises(ExplanationApiError, match="RuntimeError"):
        generate_explanation(_sample_context(), settings=settings)


def test_generate_explanation_mocked_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """generate_explanation passes serialized context and validates mocked output."""
    captured_prompts: list[str] = []

    async def fake_runner(workflow: object, prompt: str) -> object:
        captured_prompts.append(prompt)
        return {
            "findings": [
                {
                    "test_id": "CBC_HEMOGLOBIN",
                    "narrative": "The result is within the supplied reference range.",
                }
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", fake_runner)
    settings = Settings(_env_file=None, groq_api_key="test-key-not-used")
    result = generate_explanation(_sample_context(), settings=settings)

    assert len(captured_prompts) == 1
    assert "CBC_HEMOGLOBIN" in captured_prompts[0]
    assert result.findings[0].test_id == "CBC_HEMOGLOBIN"


def test_generate_explanation_forwards_settings_api_key_to_litellm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """API key from Settings reaches LiteLlm._additional_args without mutating os.environ."""
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    captured_keys: list[object] = []

    async def fake_runner(workflow: object, prompt: str) -> object:
        agent_node = next(
            node for node in workflow.graph.nodes if node.name == "explanation_agent"
        )
        captured_keys.append(agent_node.model._additional_args.get("api_key"))
        return {
            "findings": [
                {"test_id": "CBC_HEMOGLOBIN", "narrative": "Within reference range."}
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", fake_runner)
    settings = Settings(_env_file=None, groq_api_key="gsk_from_settings_only")
    generate_explanation(_sample_context(), settings=settings)

    assert captured_keys == ["gsk_from_settings_only"]
    assert "GROQ_API_KEY" not in __import__("os").environ

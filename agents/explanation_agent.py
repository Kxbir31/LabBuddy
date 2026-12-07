"""Google ADK explanation agent integration using Groq via LiteLLM."""

import asyncio
import logging
import os

from google.adk.agents import LlmAgent
from google.adk.models.lite_llm import LiteLlm
from google.adk.runners import InMemoryRunner
from google.adk.workflow import START, Workflow
from google.genai import types
from openai import OpenAIError
from pydantic import ValidationError

from agents.explanation_schemas import ExplanationResponse, ReportExplanationContext
from config.settings import Settings, get_settings

APP_NAME = "labbuddy_explanation"
USER_ID = "explanation_runner"
OUTPUT_KEY = "explanation_response"

EXPLANATION_SYSTEM_INSTRUCTION = """
You are a cautious blood-report explanation assistant.
You will receive a JSON object containing verified laboratory facts prepared by Python.
Your job is ONLY to write clear, neutral, understandable narratives for each supplied test.

Strict rules:
- Produce exactly one finding per supplied test, using the exact test_id provided.
- Explain observations using ONLY the supplied values, units, reference ranges, statuses, transitions, and profile statistics.
- Describe historical trends only when supported by supplied transitions.
- Use the supplied status (LOW, NORMAL, HIGH) without recalculating or overriding it.
- Mention when reference ranges differ between reports if range_differs is true.
- Distinguish an isolated abnormal result from a persistent abnormal pattern using the supplied profile.
- Mention numerical changes only when the supplied transition already contains them.
- Never claim a change is clinically significant.
- Never diagnose medical conditions, suggest medications, supplements, or treatments, or use alarming language.
- Clearly acknowledge when historical information is insufficient, and never infer missing facts.
""".strip()

logger = logging.getLogger(__name__)


class ExplanationGenerationError(Exception):
    """Base exception for explanation-agent failures."""


class MissingGroqApiKeyError(ExplanationGenerationError):
    """Raised when GROQ_API_KEY is missing from settings and environment."""


class EmptyExplanationContextError(ExplanationGenerationError):
    """Raised when an explanation is requested for a context with no tests."""


class ExplanationApiError(ExplanationGenerationError):
    """Raised when the underlying ADK or Groq model call fails."""


class InvalidExplanationResponseError(ExplanationGenerationError):
    """Raised when the model output fails schema or test_id validation."""


def build_explanation_agent(
    model_name: str | None = None, api_key: str | None = None
) -> LlmAgent:
    """Construct the ADK LlmAgent configured for ExplanationResponse output."""
    active_model = model_name or get_settings().model_name
    llm_kwargs = {"api_key": api_key} if api_key else {}
    return LlmAgent(
        name="explanation_agent",
        model=LiteLlm(model=active_model, **llm_kwargs),
        instruction=EXPLANATION_SYSTEM_INSTRUCTION,
        output_schema=ExplanationResponse,
        output_key=OUTPUT_KEY,
    )


def build_explanation_workflow(
    model_name: str | None = None, api_key: str | None = None
) -> Workflow:
    """Wrap the explanation LlmAgent in an ADK graph Workflow."""
    agent = build_explanation_agent(model_name=model_name, api_key=api_key)
    return Workflow(name="explanation_workflow", edges=[(START, agent)])


def serialize_explanation_context(
    context: ReportExplanationContext,
    corrective_feedback: list[str] | None = None,
) -> str:
    """Validate non-empty context and serialize it safely to JSON for the agent."""
    if not context.tests:
        raise EmptyExplanationContextError(
            "Cannot generate explanation for an empty ReportExplanationContext."
        )
    context_json = context.model_dump_json(indent=2)
    if not corrective_feedback:
        return context_json

    feedback_lines = "\n".join(f"- {item}" for item in corrective_feedback)
    return (
        "CORRECTION REQUIRED. Your previous response failed deterministic validation.\n"
        "Fix ONLY the factual issues listed below. Preserve all correct portions, keep "
        "the exact supplied test_ids, and do not introduce any new unsupported facts.\n\n"
        f"Validation errors:\n{feedback_lines}\n\n"
        f"Authoritative context:\n{context_json}"
    )


def _parse_raw_response(raw_output: object) -> ExplanationResponse:
    """Parse raw agent output into ExplanationResponse or raise a clear error."""
    if raw_output is None:
        raise InvalidExplanationResponseError(
            "Explanation agent returned no structured output."
        )
    try:
        if isinstance(raw_output, str):
            return ExplanationResponse.model_validate_json(raw_output)
        return ExplanationResponse.model_validate(raw_output)
    except ValidationError as exc:
        raise InvalidExplanationResponseError(
            f"Explanation output failed schema validation: {exc}"
        ) from exc


def validate_explanation_response(
    raw_output: object, expected_test_ids: list[str]
) -> ExplanationResponse:
    """Validate structured output schema and exact 1-to-1 test_id coverage."""
    response = _parse_raw_response(raw_output)
    expected_set = set(expected_test_ids)
    seen_ids: set[str] = set()

    for finding in response.findings:
        if finding.test_id in seen_ids:
            raise InvalidExplanationResponseError(
                f"Duplicate finding returned for test_id: {finding.test_id}"
            )
        if finding.test_id not in expected_set:
            raise InvalidExplanationResponseError(
                f"Unexpected test_id returned by model: {finding.test_id}"
            )
        seen_ids.add(finding.test_id)

    missing_ids = [tid for tid in expected_test_ids if tid not in seen_ids]
    if missing_ids:
        raise InvalidExplanationResponseError(
            f"Missing findings for test_id(s): {', '.join(missing_ids)}"
        )
    return response


async def _run_workflow_async(workflow: Workflow, prompt: str) -> object:
    """Execute the ADK workflow with InMemoryRunner and return raw output."""
    runner = InMemoryRunner(node=workflow, app_name=APP_NAME)
    session = await runner.session_service.create_session(
        app_name=APP_NAME, user_id=USER_ID
    )
    message = types.Content(role="user", parts=[types.Part(text=prompt)])
    async for _ in runner.run_async(
        user_id=USER_ID, session_id=session.id, new_message=message
    ):
        pass
    updated = await runner.session_service.get_session(
        app_name=APP_NAME, user_id=USER_ID, session_id=session.id
    )
    return updated.state.get(OUTPUT_KEY)


def _execute_explanation_workflow(workflow: Workflow, prompt: str) -> object:
    """Run the explanation workflow synchronously and map transport errors.

    Uses `asyncio.run()` for the synchronous public API; callers already inside
    a running event loop should await `_run_workflow_async` instead.
    """
    try:
        return asyncio.run(_run_workflow_async(workflow, prompt))
    except (OpenAIError, OSError, RuntimeError, ValueError) as exc:
        raise ExplanationApiError(
            f"Explanation model request failed: {type(exc).__name__}"
        ) from exc


def _resolve_api_key(settings: Settings) -> str:
    """Return the configured Groq API key or raise MissingGroqApiKeyError."""
    api_key = settings.groq_api_key or os.environ.get("GROQ_API_KEY")
    if not api_key or not api_key.strip():
        raise MissingGroqApiKeyError(
            "GROQ_API_KEY is not configured; cannot call explanation agent."
        )
    return api_key


def generate_explanation(
    context: ReportExplanationContext,
    settings: Settings | None = None,
    corrective_feedback: list[str] | None = None,
) -> ExplanationResponse:
    """Generate a validated ExplanationResponse for a ReportExplanationContext."""
    serialized_context = serialize_explanation_context(
        context, corrective_feedback=corrective_feedback
    )
    active_settings = settings or get_settings()
    api_key = _resolve_api_key(active_settings)

    workflow = build_explanation_workflow(
        model_name=active_settings.model_name, api_key=api_key
    )
    logger.info(
        "Generating explanation for %d test(s) using model=%s.",
        len(context.tests),
        active_settings.model_name,
    )
    raw_output = _execute_explanation_workflow(workflow, serialized_context)
    expected_ids = [test.test_id for test in context.tests]
    return validate_explanation_response(raw_output, expected_ids)

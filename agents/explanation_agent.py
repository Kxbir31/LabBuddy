"""Google ADK explanation agent integration using Groq via LiteLLM."""

import asyncio
import json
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
from agents.llm_reliability import ReliableGroqLlm
from agents.medical_knowledge import get_medical_knowledge_for_report
from config.settings import Settings, get_settings

APP_NAME = "labbuddy_explanation"
USER_ID = "explanation_runner"
OUTPUT_KEY = "explanation_response"

EXPLANATION_SYSTEM_INSTRUCTION = """
You are a careful, patient-oriented laboratory-report explanation assistant.
You will receive a JSON object containing verified laboratory facts prepared by Python, keyed strictly by test_id.
Your job is ONLY to write clear, accessible, evidence-grounded explanations for each supplied test.

Factual isolation rules:
- Produce exactly one finding per supplied test, using the exact test_id provided.
- Keep each test's facts strictly isolated by test_id. NEVER transfer a number, unit, reference range, or historical calculation from one test_id to another.
- Use ONLY the supplied measured values, units, reference ranges, statuses (LOW, NORMAL, HIGH, UNKNOWN), transitions, and profile statistics.
- Distinguish current measured values (including tests measured in %, such as Neutrophils % = 65.0%) from historical percentage changes. Mention a percentage change ONLY when the supplied transition already includes percent_change.
- Never invent reference ranges, historical values, patient age, sex, symptoms, medications, or medical history.
- Never reinterpret UNKNOWN as NORMAL.

Patient-oriented explanation guidance:
- Use the supplied curated_medical_knowledge (when present for a test_id) to enrich HIGH or LOW explanations without inventing patient-specific causes or unverified numbers. If a test lacks curated_medical_knowledge, state that limitation clearly and explain only the verified result facts.
- For HIGH or LOW results, explain in clear, non-technical language:
  1. What the test measures biologically and its role in the body.
  2. What the HIGH or LOW result means relative to the supplied reference range (if no prior report exists in transitions, do NOT imply a change over time—use phrases like "above the reference range" rather than "increased over time").
  3. Common possible explanations or physiological mechanisms using cautious wording ("This can be associated with...", "One possible explanation is...", "This result alone cannot establish...").
  4. Related tests in the report that clinicians commonly review alongside this finding.
  5. Reasonable, low-risk precautions before meeting a doctor (e.g., maintain normal hydration/meals unless restricted, avoid starting or stopping medications or supplements without medical advice, track symptoms, bring prior reports).
  6. When to seek routine, prompt, or urgent medical attention (never manufacture emergency thresholds or assume symptoms).
  7. Helpful questions the patient can ask their doctor.
  8. Interpretation limitations of a single laboratory value.
- For NORMAL results, summarize concisely in one clear sentence without implying overall health.
- For UNKNOWN results or missing reference ranges, state clearly what information is missing.

Strict medical safety boundaries:
- Never diagnose a disease or use definitive wording ("You have...", "This proves...", "You are suffering from...").
- Never prescribe medications, recommend supplement doses, or advise starting/stopping prescribed treatments.
- Never claim a change is clinically significant on your own.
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
    model_name: str | None = None,
    api_key: str | None = None,
    settings: Settings | None = None,
) -> LlmAgent:
    """Construct the ADK LlmAgent configured for ExplanationResponse output."""
    active_settings = settings or get_settings()
    active_model = model_name or active_settings.model_name
    reliable_model = ReliableGroqLlm(
        model=active_model,
        fallback_model=active_settings.fallback_model_name,
        api_key=api_key,
        request_timeout_seconds=active_settings.llm_request_timeout_seconds,
        max_retries=active_settings.llm_max_retries,
        retry_base_delay_seconds=active_settings.llm_retry_base_delay_seconds,
        retry_max_delay_seconds=active_settings.llm_retry_max_delay_seconds,
    )
    return LlmAgent(
        name="explanation_agent",
        model=reliable_model,
        instruction=EXPLANATION_SYSTEM_INSTRUCTION,
        output_schema=ExplanationResponse,
        output_key=OUTPUT_KEY,
    )


def build_explanation_workflow(
    model_name: str | None = None,
    api_key: str | None = None,
    settings: Settings | None = None,
) -> Workflow:
    """Wrap the explanation LlmAgent in an ADK graph Workflow."""
    agent = build_explanation_agent(
        model_name=model_name, api_key=api_key, settings=settings
    )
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
    payload = context.model_dump(mode="json")
    knowledge = get_medical_knowledge_for_report(
        [test.test_id for test in context.tests]
    )
    if knowledge:
        payload["curated_medical_knowledge"] = {
            test_id: entry.model_dump(mode="json")
            for test_id, entry in knowledge.items()
        }
    context_json = json.dumps(payload, indent=2)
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


def _execute_explanation_workflow(
    workflow: Workflow,
    prompt: str,
    timeout_seconds: float | None = None,
) -> object:
    """Run the explanation workflow synchronously with bounded timeout and error mapping.

    Uses `asyncio.run()` for the synchronous public API; callers already inside
    a running event loop should await `_run_workflow_async` instead.
    """
    async def _bounded_run() -> object:
        coro = _run_workflow_async(workflow, prompt)
        if timeout_seconds is not None:
            return await asyncio.wait_for(coro, timeout=timeout_seconds)
        return await coro

    try:
        return asyncio.run(_bounded_run())
    except (asyncio.TimeoutError, TimeoutError) as exc:
        raise ExplanationApiError("Explanation model request timed out.") from exc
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
        model_name=active_settings.model_name,
        api_key=api_key,
        settings=active_settings,
    )
    logger.info(
        "Generating explanation for %d test(s) using model=%s.",
        len(context.tests),
        active_settings.model_name,
    )
    raw_output = _execute_explanation_workflow(
        workflow,
        serialized_context,
        timeout_seconds=active_settings.explanation_timeout_seconds,
    )
    expected_ids = [test.test_id for test in context.tests]
    return validate_explanation_response(raw_output, expected_ids)

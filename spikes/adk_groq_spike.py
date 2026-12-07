"""ADK + Groq compatibility spike using a graph-based Workflow."""

import asyncio
import logging
import os

from dotenv import load_dotenv
from google.adk.agents import Context, LlmAgent
from google.adk.models.lite_llm import LiteLlm
from google.adk.runners import InMemoryRunner
from google.adk.workflow import START, Workflow, node
from google.genai import types
from pydantic import BaseModel

PRIMARY_MODEL = "groq/openai/gpt-oss-20b"
FALLBACK_MODEL = "groq/openai/gpt-oss-120b"
APP_NAME = "labbuddy_spike"
USER_ID = "spike_user"

logger = logging.getLogger(__name__)


class SpikeStructuredReply(BaseModel):
    """Structured output schema for verifying Pydantic-bound replies."""

    topic: str
    summary: str


def lookup_unit(biomarker: str) -> str:
    """Return a standard unit for a sample biomarker to test tool calling."""
    units = {"hemoglobin": "g/dL", "glucose": "mg/dL"}
    return units.get(biomarker.lower(), "unknown")


@node
def seed_state(ctx: Context) -> None:
    """Write an initial value into session state before the agent runs."""
    ctx.state["spike_topic"] = "hemoglobin"


@node
def verify_state(ctx: Context) -> None:
    """Read state written by earlier nodes to confirm state propagation."""
    ctx.state["verified_topic"] = ctx.state.get("spike_topic")
    ctx.state["verified_reply"] = ctx.state.get("agent_reply")


def build_plain_workflow(model_name: str = PRIMARY_MODEL) -> Workflow:
    """Build the minimal START -> function -> LlmAgent -> function workflow."""
    agent = LlmAgent(
        name="groq_plain_agent",
        model=LiteLlm(model=model_name),
        instruction="Reply in one short sentence about the topic in state.",
        output_key="agent_reply",
    )
    return Workflow(
        name="plain_spike_workflow",
        edges=[(START, seed_state, agent, verify_state)],
    )


def build_structured_workflow(model_name: str = PRIMARY_MODEL) -> Workflow:
    """Build a workflow whose LlmAgent returns a Pydantic-bound response."""
    agent = LlmAgent(
        name="groq_schema_agent",
        model=LiteLlm(model=model_name),
        instruction="Return a JSON object with topic and a one-sentence summary.",
        output_schema=SpikeStructuredReply,
        output_key="structured_reply",
    )
    return Workflow(
        name="structured_spike_workflow",
        edges=[(START, seed_state, agent, verify_state)],
    )


def build_tool_workflow(model_name: str = PRIMARY_MODEL) -> Workflow:
    """Build a workflow whose LlmAgent calls a Python tool function."""
    agent = LlmAgent(
        name="groq_tool_agent",
        model=LiteLlm(model=model_name),
        instruction="Use lookup_unit for hemoglobin and state the unit.",
        tools=[lookup_unit],
        output_key="agent_reply",
    )
    return Workflow(
        name="tool_spike_workflow",
        edges=[(START, seed_state, agent, verify_state)],
    )


async def run_workflow(workflow: Workflow, prompt: str) -> dict[str, object]:
    """Execute a Workflow with InMemoryRunner and return the final state."""
    runner = InMemoryRunner(node=workflow, app_name=APP_NAME)
    session = await runner.session_service.create_session(
        app_name=APP_NAME,
        user_id=USER_ID,
    )
    message = types.Content(role="user", parts=[types.Part(text=prompt)])
    async for _ in runner.run_async(
        user_id=USER_ID,
        session_id=session.id,
        new_message=message,
    ):
        pass
    updated = await runner.session_service.get_session(
        app_name=APP_NAME,
        user_id=USER_ID,
        session_id=session.id,
    )
    return dict(updated.state)


async def run_all_checks(
    model_name: str = PRIMARY_MODEL,
) -> dict[str, dict[str, object]]:
    """Run plain, structured, and tool workflows against the given model."""
    return {
        "plain": await run_workflow(build_plain_workflow(model_name), "Say hi."),
        "structured": await run_workflow(
            build_structured_workflow(model_name), "Summarize hemoglobin."
        ),
        "tool": await run_workflow(
            build_tool_workflow(model_name), "What unit is hemoglobin?"
        ),
    }


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    load_dotenv()
    if not os.environ.get("GROQ_API_KEY"):
        logger.warning("GROQ_API_KEY is not set; skipping live Groq calls.")
    else:
        results = asyncio.run(run_all_checks(PRIMARY_MODEL))
        logger.info("Spike results: %s", results)

"""Tests for the ADK + Groq workflow spike."""

import asyncio
import os

import pytest
from google.adk.agents import Context
from google.adk.workflow import START, Workflow, node

from spikes.adk_groq_spike import (
    PRIMARY_MODEL,
    build_plain_workflow,
    build_structured_workflow,
    build_tool_workflow,
    run_workflow,
)

HAS_GROQ_KEY = bool(os.environ.get("GROQ_API_KEY"))
SKIP_REASON = "GROQ_API_KEY is not set; skipping live Groq API test."


def test_workflow_graph_builds_with_expected_nodes() -> None:
    """Verify the spike workflow graph contains START, agent, and function nodes."""
    workflow = build_plain_workflow(PRIMARY_MODEL)
    node_names = [graph_node.name for graph_node in workflow.graph.nodes]
    assert node_names == ["__START__", "seed_state", "groq_plain_agent", "verify_state"]


def test_state_propagates_between_function_nodes() -> None:
    """Verify state written in one function node is readable in the next node."""

    @node
    def write_node(ctx: Context) -> None:
        ctx.state["spike_topic"] = "hemoglobin"

    @node
    def read_node(ctx: Context) -> None:
        ctx.state["seen_topic"] = ctx.state.get("spike_topic")

    workflow = Workflow(name="state_test_wf", edges=[(START, write_node, read_node)])
    final_state = asyncio.run(run_workflow(workflow, "check state"))
    assert final_state["seen_topic"] == "hemoglobin"


@pytest.mark.skipif(not HAS_GROQ_KEY, reason=SKIP_REASON)
def test_live_groq_plain_reply() -> None:
    """Verify a live Groq plain-text reply populates state."""
    final_state = asyncio.run(
        run_workflow(build_plain_workflow(PRIMARY_MODEL), "Say hi.")
    )
    assert final_state.get("agent_reply")
    assert final_state.get("verified_topic") == "hemoglobin"


@pytest.mark.skipif(not HAS_GROQ_KEY, reason=SKIP_REASON)
def test_live_groq_structured_reply() -> None:
    """Verify a live Groq Pydantic-bound reply populates structured state."""
    final_state = asyncio.run(
        run_workflow(build_structured_workflow(PRIMARY_MODEL), "Summarize hemoglobin.")
    )
    assert final_state.get("structured_reply") is not None


@pytest.mark.skipif(not HAS_GROQ_KEY, reason=SKIP_REASON)
def test_live_groq_tool_call() -> None:
    """Verify a live Groq agent can invoke a Python tool function."""
    final_state = asyncio.run(
        run_workflow(build_tool_workflow(PRIMARY_MODEL), "What unit is hemoglobin?")
    )
    assert "g/dL" in str(final_state.get("agent_reply", ""))

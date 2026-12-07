# ADK + Groq Compatibility Spike Findings

## Pinned Versions

- `google-adk==2.16.0`
- `litellm==1.112.2`

## Working Import Lines

```python
from google.adk.agents import Context, LlmAgent
from google.adk.models.lite_llm import LiteLlm
from google.adk.runners import InMemoryRunner
from google.adk.workflow import START, Workflow, node
from google.genai import types
from pydantic import BaseModel
```

## Declaring Nodes and Edges

- **Function node:** Decorate a plain Python function with `@node` (from `google.adk.workflow`). It can accept `ctx: Context` and/or parameters whose names match keys in `ctx.state`.
- **Agent node:** Instantiate `LlmAgent` with `model=LiteLlm(model="groq/openai/gpt-oss-20b")` (or `groq/llama-3.3-70b-versatile` as fallback).
- **Edges and graph:** Pass a list of tuples to `Workflow(name=..., edges=[(START, fn_1, agent, fn_2)])`. Each tuple declares a sequential chain of edges.

## Passing State Between Nodes

- Nodes mutate `ctx.state["key"] = value`.
- `LlmAgent` writes its final response to `ctx.state[output_key]` when `output_key` is set.
- Downstream `@node` functions read state via `ctx.state.get("key")` or by declaring a typed parameter matching the state key name.

## How to Run

`Workflow` inherits from `BaseNode` (not `BaseAgent`). Pass it to `InMemoryRunner` using the `node=` keyword argument:

```python
runner = InMemoryRunner(node=workflow, app_name="labbuddy_spike")
session = await runner.session_service.create_session(
    app_name="labbuddy_spike", user_id="spike_user"
)
async for event in runner.run_async(
    user_id="spike_user",
    session_id=session.id,
    new_message=types.Content(role="user", parts=[types.Part(text="...")]),
):
    pass
```

Alternatively, run the spike module directly after setting `GROQ_API_KEY` in `.env`:

```bash
.venv/bin/python spikes/adk_groq_spike.py
```

## Verification Results

All four checks were verified live against `groq/openai/gpt-oss-20b` (fallback `groq/llama-3.3-70b-versatile` was not needed):

1. **Plain text reply (`groq/openai/gpt-oss-20b`):** **PASSED.** `LlmAgent` returned a plain text response (`"Hi!"`) stored under `ctx.state["agent_reply"]`.
2. **Schema-bound (Pydantic `output_schema`) reply:** **PASSED.** `LlmAgent` with `output_schema=SpikeStructuredReply` returned a validated dict (`{"topic": "Hemoglobin", "summary": "..."}`) stored under `ctx.state["structured_reply"]`.
3. **Tool / function call:** **PASSED.** `LlmAgent` with `tools=[lookup_unit]` invoked `lookup_unit("hemoglobin")` and incorporated `"g/dL"` into `ctx.state["agent_reply"]`.
4. **State propagation across nodes:** **PASSED.** `seed_state` wrote `ctx.state["spike_topic"] = "hemoglobin"`, and `verify_state` (downstream of the `LlmAgent`) read both `ctx.state["spike_topic"]` and `ctx.state["agent_reply"]`.

## Problems and Workarounds

- **Workflow is a `BaseNode`, not `BaseAgent`:** Passing `Workflow` positionally to `InMemoryRunner(workflow)` binds it to `agent=` and fails; pass `InMemoryRunner(node=workflow, app_name=...)` instead.
- **Python 3.13 instead of 3.11:** Python 3.11 is not installed on this machine, so `.venv` uses Python 3.13.12. All pinned packages install and run cleanly on 3.13.12.
- **Keep normal `pytest` runs free of API quota:** `tests/test_adk_groq_integration.py` checks `os.environ.get("GROQ_API_KEY")` without calling `load_dotenv()`, so `pytest` skips live Groq tests even when `.env` is present.

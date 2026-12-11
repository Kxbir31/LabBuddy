"""Day 3C.1 regression tests for parameter-aware grounding, native SqliteSessionService, and agent safety."""

import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from google.adk.agents import LlmAgent
from google.adk.errors._stale_session_error import StaleSessionError
from google.adk.events import Event, EventActions
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.sessions.base_session_service import GetSessionConfig
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types

from agents.chat_grounding import validate_chat_response
from agents.longitudinal_chat_agent import CHAT_APP_NAME
from app.config import AppSettings
from app.dependencies import get_chat_service
from app.exceptions import ProcessingError, ValidationAppError
from app.main import create_app
from config.settings import Settings
from services.application.chat_service import LongitudinalChatService
from services.test_catalog import load_catalog


def _multi_param_trace() -> list[dict[str, Any]]:
    return [
        {
            "tool_name": "get_user_snapshot",
            "arguments": {},
            "output": {
                "items": [
                    {
                        "parameter_id": "CBC_HEMOGLOBIN",
                        "canonical_name": "Hemoglobin",
                        "canonical_unit": "g/dL",
                        "history_available": True,
                        "latest_value": 13.0,
                        "latest_value_canonical": 13.0,
                        "latest_unit": "g/dL",
                        "latest_report_date": "2026-02-01",
                        "status": "NORMAL",
                        "ref_original_text": "13.0 - 17.0",
                        "previous_exists": True,
                        "previous_value": 12.0,
                        "previous_value_canonical": 12.0,
                        "absolute_difference": 1.0,
                        "comparable": True,
                    },
                    {
                        "parameter_id": "LDL_CHOLESTEROL",
                        "canonical_name": "LDL Cholesterol",
                        "canonical_unit": "mg/dL",
                        "history_available": True,
                        "latest_value": 100.0,
                        "latest_value_canonical": 100.0,
                        "latest_unit": "mg/dL",
                        "latest_report_date": "2026-03-01",
                        "status": "HIGH",
                        "ref_original_text": "< 100",
                        "previous_exists": False,
                    },
                ],
                "limitations": [],
            },
        },
        {
            "tool_name": "compare_parameter_observations",
            "arguments": {"parameter_id": "CBC_HEMOGLOBIN"},
            "output": {
                "parameter_id": "CBC_HEMOGLOBIN",
                "parameter_name": "Hemoglobin",
                "comparison_available": True,
                "current_observation": {
                    "report_date": "2026-02-01",
                    "value": 13.0,
                    "value_canonical": 13.0,
                    "unit": "g/dL",
                    "unit_normalized": "g/dL",
                    "status": "NORMAL",
                    "ref_original_text": "13.0 - 17.0",
                },
                "previous_observation": {
                    "report_date": "2026-01-01",
                    "value": 12.0,
                    "value_canonical": 12.0,
                    "unit": "g/dL",
                    "unit_normalized": "g/dL",
                    "status": "LOW",
                    "ref_original_text": "13.0 - 17.0",
                },
                "comparison": {
                    "comparable": True,
                    "previous_value_canonical": 12.0,
                    "current_value_canonical": 13.0,
                    "unit": "g/dL",
                    "absolute_change": 1.0,
                    "percent_change": 8.33,
                    "direction": "increased",
                    "previous_status": "LOW",
                    "current_status": "NORMAL",
                    "status_transition": "returned_to_normal",
                    "range_differs": False,
                },
                "limitations": [],
            },
        },
    ]


def test_grounding_parameter_aware_validation_and_fail_safe() -> None:
    """Verify per-parameter, per-observation grounding and safe claim removal."""
    catalog = load_catalog()
    trace = _multi_param_trace()

    # 1. Correct multi-parameter with different units -> VALID
    ok = validate_chat_response(
        "Your Hemoglobin on 2026-02-01 was 13.0 g/dL (NORMAL, reference range 13.0 - 17.0) "
        "and increased by 1.0 g/dL (8.33%). Your LDL Cholesterol on 2026-03-01 was 100.0 mg/dL (HIGH).",
        trace,
        user_message="Show my hemoglobin and LDL",
        registry_entries=catalog,
    )
    assert ok.status == "VALID"
    assert ok.warnings == []

    # 2. Cross-parameter value transfer (100 mg/dL assigned to Hemoglobin) -> WARNING & removed
    cross = validate_chat_response(
        "Your Hemoglobin on 2026-02-01 was 100.0 mg/dL.",
        trace,
        user_message="What is my hemoglobin?",
        registry_entries=catalog,
    )
    assert cross.status == "WARNING"
    assert "100.0 mg/dL" not in cross.safe_response

    # 3. Correct value with wrong unit (13.0 mg/dL for Hemoglobin) -> WARNING
    wrong_unit = validate_chat_response(
        "Your Hemoglobin on 2026-02-01 was 13.0 mg/dL.",
        trace,
        registry_entries=catalog,
    )
    assert wrong_unit.status == "WARNING"
    assert "13.0 mg/dL" not in wrong_unit.safe_response

    # 4. Unsupported parameter name (TSH not in trace) -> WARNING
    wrong_param = validate_chat_response(
        "Your TSH on 2026-02-01 was 2.5 mIU/L.",
        trace,
        registry_entries=catalog,
    )
    assert wrong_param.status == "WARNING"
    assert "TSH" not in wrong_param.safe_response

    # 5. Incorrect status (Hemoglobin HIGH instead of NORMAL) -> WARNING
    wrong_status = validate_chat_response(
        "Your Hemoglobin on 2026-02-01 was 13.0 g/dL (HIGH).",
        trace,
        registry_entries=catalog,
    )
    assert wrong_status.status == "WARNING"
    assert "(HIGH)" not in wrong_status.safe_response or "Hemoglobin" in wrong_status.safe_response

    # 6. Incorrect reference range -> WARNING
    wrong_range = validate_chat_response(
        "Your Hemoglobin was 13.0 g/dL (reference range 10.0 - 12.0).",
        trace,
        registry_entries=catalog,
    )
    assert wrong_range.status == "WARNING"
    assert "10.0 - 12.0" not in wrong_range.safe_response

    # 7. Incorrect trend direction (decreased when increased) -> WARNING
    wrong_trend = validate_chat_response(
        "Your Hemoglobin decreased to 13.0 g/dL.",
        trace,
        registry_entries=catalog,
    )
    assert wrong_trend.status == "WARNING"
    assert "decreased" not in wrong_trend.safe_response

    # 8. Unsupported date -> WARNING
    wrong_date = validate_chat_response(
        "Your Hemoglobin on 2025-05-05 was 13.0 g/dL.",
        trace,
        registry_entries=catalog,
    )
    assert wrong_date.status == "WARNING"
    assert "2025-05-05" not in wrong_date.safe_response

    # 9. Ordinary value disguised as percentage (13% instead of 8.33%) -> WARNING
    fake_pct = validate_chat_response(
        "Your Hemoglobin changed by 13%.",
        trace,
        registry_entries=catalog,
    )
    assert fake_pct.status == "WARNING"
    assert "13%" not in fake_pct.safe_response

    # 10b. Same parameter, wrong observation date for value (2026-01-01 had 12.0, not 13.0) -> WARNING
    wrong_obs_date = validate_chat_response(
        "Your Hemoglobin on 2026-01-01 was 13.0 g/dL.",
        trace,
        user_message="Show my hemoglobin",
        registry_entries=catalog,
    )
    assert wrong_obs_date.status == "WARNING"
    assert "2026-01-01" not in wrong_obs_date.safe_response or "13.0" not in wrong_obs_date.safe_response

    # 11. Missing observation statement passes
    missing_trace = [
        {
            "tool_name": "get_parameter_history",
            "arguments": {"parameter_id": "TSH"},
            "output": {
                "parameter_id": "TSH",
                "parameter_name": "TSH",
                "history_available": False,
                "observations": [],
                "limitations": ["No matching observations found for this parameter."],
            },
        }
    ]
    missing_ok = validate_chat_response(
        "No verified observations were found for TSH.",
        missing_trace,
        user_message="Show my TSH history",
        registry_entries=catalog,
    )
    assert missing_ok.status == "VALID"


def test_grounding_empty_trace_greeting_vs_historical_query() -> None:
    """Greetings and general questions pass with empty trace; historical queries fail safely."""
    catalog = load_catalog()

    greeting = validate_chat_response(
        "Hello! How can I help you explore your laboratory reports today?",
        [],
        user_message="Hello!",
        registry_entries=catalog,
    )
    assert greeting.status == "VALID"

    general = validate_chat_response(
        "LabBuddy helps you review uploaded PDF lab reports and track verified trends over time.",
        [],
        user_message="How does LabBuddy work?",
        registry_entries=catalog,
    )
    assert general.status == "VALID"

    # Historical query answered without calling tools -> WARNING and fail-safe replacement
    ungrounded_hist = validate_chat_response(
        "Your latest hemoglobin was 14.5 g/dL.",
        [],
        user_message="What is my latest hemoglobin?",
        registry_entries=catalog,
    )
    assert ungrounded_hist.status == "WARNING"
    assert "14.5" not in ungrounded_hist.safe_response

    # Safety violation -> WARNING and replacement
    unsafe = validate_chat_response(
        "This proves you have iron deficiency anemia. Start taking iron 65mg.",
        _multi_param_trace(),
        user_message="What does my hemoglobin mean?",
        registry_entries=catalog,
    )
    assert unsafe.status == "WARNING"
    assert "65mg" not in unsafe.safe_response
    assert "anemia" not in unsafe.safe_response


def test_native_sqlite_session_lifecycle_concurrency_and_filtering(tmp_path: Path) -> None:
    """Verify ADK native SqliteSessionService: restart, GetSessionConfig, state scopes, partial, stale."""
    db_file = tmp_path / "native_sessions.db"

    async def _run() -> None:
        ss = SqliteSessionService(db_path=str(db_file))
        try:
            sess = await ss.create_session(
                app_name=CHAT_APP_NAME,
                user_id="u1",
                state={"app:ver": "1", "user:pref": "metric", "sess_k": "v1"},
            )
            # Partial event must NOT be persisted.
            partial_ev = Event(
                author="model",
                partial=True,
                content=types.Content(role="model", parts=[types.Part(text="partial chunk")]),
            )
            await ss.append_event(sess, partial_ev)

            # Append 3 persisted events with state_delta (including temp: which must be trimmed).
            for i in range(1, 4):
                ev = Event(
                    author="user" if i % 2 else "model",
                    timestamp=100.0 + i,
                    content=types.Content(
                        role="user" if i % 2 else "model",
                        parts=[types.Part(text=f"msg {i}")],
                    ),
                    actions=EventActions(
                        state_delta={"temp:scratch": f"tmp{i}", "turn": i}
                    ),
                )
                await ss.append_event(sess, ev)

            # Reload in a second SqliteSessionService instance (simulating restart).
            ss2 = SqliteSessionService(db_path=str(db_file))
            try:
                loaded_all = await ss2.get_session(
                    app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.id
                )
                assert loaded_all is not None
                assert len(loaded_all.events) == 3
                assert [e.content.parts[0].text for e in loaded_all.events] == [
                    "msg 1",
                    "msg 2",
                    "msg 3",
                ]
                assert loaded_all.state["app:ver"] == "1"
                assert loaded_all.state["user:pref"] == "metric"
                assert loaded_all.state["turn"] == 3
                assert "temp:scratch" not in loaded_all.state

                # num_recent_events=0 MUST return 0 events!
                zero_ev = await ss2.get_session(
                    app_name=CHAT_APP_NAME,
                    user_id="u1",
                    session_id=sess.id,
                    config=GetSessionConfig(num_recent_events=0),
                )
                assert zero_ev is not None
                assert zero_ev.events == []

                # num_recent_events=1 returns last 1 event.
                one_ev = await ss2.get_session(
                    app_name=CHAT_APP_NAME,
                    user_id="u1",
                    session_id=sess.id,
                    config=GetSessionConfig(num_recent_events=1),
                )
                assert one_ev is not None
                assert [e.content.parts[0].text for e in one_ev.events] == ["msg 3"]

                # after_timestamp filtering.
                after_ev = await ss2.get_session(
                    app_name=CHAT_APP_NAME,
                    user_id="u1",
                    session_id=sess.id,
                    config=GetSessionConfig(after_timestamp=102.0),
                )
                assert after_ev is not None
                assert [e.content.parts[0].text for e in after_ev.events] == [
                    "msg 2",
                    "msg 3",
                ]

                # Concurrent stale-session protection: stale copy fails with StaleSessionError.
                stale_copy = loaded_all.model_copy(deep=True)
                await ss2.append_event(
                    loaded_all,
                    Event(
                        author="user",
                        timestamp=200.0,
                        content=types.Content(role="user", parts=[types.Part(text="winner")]),
                    ),
                )
                with pytest.raises(StaleSessionError):
                    await ss2.append_event(
                        stale_copy,
                        Event(
                            author="user",
                            timestamp=201.0,
                            content=types.Content(role="user", parts=[types.Part(text="stale")]),
                        ),
                    )

                # Cross-user isolation & delete cascade.
                assert (
                    await ss2.get_session(
                        app_name=CHAT_APP_NAME, user_id="u2", session_id=sess.id
                    )
                    is None
                )
                await ss2.delete_session(
                    app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.id
                )
                assert (
                    await ss2.get_session(
                        app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.id
                    )
                    is None
                )
            finally:
                await ss2.close()
        finally:
            await ss.close()

    asyncio.run(_run())


class _EmptyReplyLlm(BaseLlm):
    model: str = "fake-empty-llm"

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        yield LlmResponse(content=types.Content(role="model", parts=[]))


class _HallucinatingLlm(BaseLlm):
    model: str = "fake-hallucinating-llm"

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        last = llm_request.contents[-1]
        has_tool = bool(
            last and last.parts and any(getattr(p, "function_response", None) for p in last.parts)
        )
        if not has_tool:
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                id="c1", name="get_parameter_history", args={"parameter_id": "CBC_HEMOGLOBIN"}
                            )
                        )
                    ],
                )
            )
            return
        # Returns hallucinated 99.9 mg/dL despite tool returning empty/different observations.
        yield LlmResponse(
            content=types.Content(
                role="model",
                parts=[types.Part(text="Your Hemoglobin was 99.9 mg/dL on 2024-01-01.")],
            )
        )


def test_chat_service_rejects_empty_and_persists_safe_override(tmp_path: Path) -> None:
    """Empty model output returns explicit error; hallucinated output is scrubbed even on reload."""
    app = create_app(app_settings=AppSettings(database_path=str(tmp_path / "hard.db")))

    def _hallucinate_builder(*, tools: list[Any]) -> LlmAgent:
        return LlmAgent(
            name="labbuddy_longitudinal_assistant",
            model=_HallucinatingLlm(),
            instruction="Test",
            tools=tools,
        )

    app.dependency_overrides[get_chat_service] = lambda: LongitudinalChatService(
        repository=app.state.repository,
        session_service=app.state.chat_session_service,
        ai_settings=Settings(_env_file=None),
        agent_builder=_hallucinate_builder,
    )

    with TestClient(app) as client:
        tok = client.post(
            "/api/v1/auth/register",
            json={"email": "h@example.com", "password": "Password123!", "full_name": "H"},
        ).json()["data"]["access_token"]
        headers = {"Authorization": f"Bearer {tok}"}

        sid = client.post("/api/v1/chat/sessions", headers=headers).json()["data"]["session_id"]
        resp = client.post(
            f"/api/v1/chat/sessions/{sid}/messages",
            headers=headers,
            json={"message": "What is my hemoglobin?"},
        )
        assert resp.status_code == 200
        body = resp.json()["data"]
        assert body["grounding_status"] == "WARNING"
        assert "99.9" not in body["reply"]

        # Reloading session history must also reflect safe_response, NOT the hallucinated text.
        hist = client.get(f"/api/v1/chat/sessions/{sid}", headers=headers).json()["data"]
        assistant_msgs = [m["content"] for m in hist["messages"] if m["role"] == "assistant"]
        assert len(assistant_msgs) == 1
        assert "99.9" not in assistant_msgs[0]

        # A second WARNING turn and a subsequent VALID greeting turn remain independent.
        resp2 = client.post(
            f"/api/v1/chat/sessions/{sid}/messages",
            headers=headers,
            json={"message": "Compare my hemoglobin"},
        )
        assert resp2.status_code == 200
        assert resp2.json()["data"]["grounding_status"] == "WARNING"
        assert "99.9" not in resp2.json()["data"]["reply"]

        hist2 = client.get(f"/api/v1/chat/sessions/{sid}", headers=headers).json()["data"]
        assistant_msgs2 = [m["content"] for m in hist2["messages"] if m["role"] == "assistant"]
        assert len(assistant_msgs2) == 2
        assert all("99.9" not in m for m in assistant_msgs2)

        # Negative num_recent_events raises ValidationAppError.
        svc = app.dependency_overrides[get_chat_service]()
        with pytest.raises(ValidationAppError):
            asyncio.run(svc.get_session_history("u1", sid, num_recent_events=-1))

        # Empty final model response raises ProcessingError (controlled 422/error, not 200).
        app.dependency_overrides[get_chat_service] = lambda: LongitudinalChatService(
            repository=app.state.repository,
            session_service=app.state.chat_session_service,
            ai_settings=Settings(_env_file=None),
            agent_builder=lambda *, tools: LlmAgent(
                name="empty_agent", model=_EmptyReplyLlm(), instruction="Test", tools=tools
            ),
        )
        err_resp = client.post(
            f"/api/v1/chat/sessions/{sid}/messages",
            headers=headers,
            json={"message": "Hello"},
        )
        assert err_resp.status_code >= 400

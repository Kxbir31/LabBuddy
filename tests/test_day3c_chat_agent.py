"""Comprehensive Day 3C tests for ADK conversational longitudinal agent, tools, sessions, grounding, and API."""

import datetime
import inspect
import os
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from google.adk.agents import LlmAgent
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

from google.adk.sessions.sqlite_session_service import SqliteSessionService

from agents.chat_grounding import validate_chat_response
from agents.longitudinal_chat_agent import (
    CHAT_APP_NAME,
    ChatAgentConfigurationError,
    build_longitudinal_chat_agent,
    resolve_groq_api_key,
)
from agents.longitudinal_tools import build_longitudinal_tools
from app.config import AppSettings
from app.dependencies import get_chat_service
from app.main import create_app
from config.settings import Settings
from database.models import DateSource
from database.repository import ReportRepository
from memory.memory_service import rebuild_user_memory
from memory.query_service import LongitudinalQueryService
from services.application.chat_service import LongitudinalChatService
from services.result_schemas import (
    ExtractionMethod,
    ParsedRange,
    ParsedResult,
    ParseOutcome,
    ParseStatus,
    RangeType,
    ResultStatus,
    SourceInfo,
)
from services.schemas import IngestedReport, LabeledDate, ReportMetadata


class _ScriptedFakeLlm(BaseLlm):
    """Deterministic ADK BaseLlm that simulates tool-calling turns without network."""

    model: str = "fake-scripted-llm"
    script_mode: str = "hb_trend"

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        # Check if a function_response already came back in this turn.
        last_content = llm_request.contents[-1] if llm_request.contents else None
        has_tool_response = bool(
            last_content
            and last_content.parts
            and any(getattr(p, "function_response", None) for p in last_content.parts)
        )

        if not has_tool_response:
            user_text = ""
            if last_content and last_content.parts:
                user_text = " ".join(
                    p.text for p in last_content.parts if getattr(p, "text", None)
                ).lower()

            if "iron" in user_text:
                call = types.FunctionCall(
                    id="call_1", name="search_parameters", args={"query": "iron"}
                )
            elif "previous" in user_text or "compare" in user_text:
                call = types.FunctionCall(
                    id="call_1",
                    name="compare_parameter_observations",
                    args={"parameter_id": "CBC_HEMOGLOBIN"},
                )
            elif "abnormal" in user_text:
                call = types.FunctionCall(
                    id="call_1",
                    name="get_latest_abnormal_parameters",
                    args={},
                )
            else:
                call = types.FunctionCall(
                    id="call_1",
                    name="get_parameter_history",
                    args={"parameter_id": "CBC_HEMOGLOBIN"},
                )
            yield LlmResponse(
                content=types.Content(
                    role="model", parts=[types.Part(function_call=call)]
                )
            )
            return

        # Tool response received -> inspect it and produce grounded text.
        func_resp = next(
            p.function_response
            for p in last_content.parts
            if getattr(p, "function_response", None)
        )
        name = func_resp.name
        resp = func_resp.response or {}
        if name == "search_parameters":
            cands = resp.get("candidates", [])
            if resp.get("ambiguous"):
                names = ", ".join(c["canonical_name"] for c in cands)
                text = f"Multiple parameters match your query: {names}. Which one would you like to inspect?"
            else:
                text = "Found 1 matching parameter."
        elif name == "compare_parameter_observations":
            comp = resp.get("comparison") or {}
            text = (
                f"Hemoglobin changed by {comp.get('absolute_change')} "
                f"({comp.get('percent_change')}%) from {comp.get('previous_value_canonical')} "
                f"to {comp.get('current_value_canonical')} g/dL."
            )
        elif name == "get_latest_abnormal_parameters":
            items = resp.get("items", [])
            text = f"You have {len(items)} abnormal parameter(s)."
        else:
            obs = resp.get("observations", [])
            if obs:
                latest = obs[-1]
                text = (
                    f"Your latest Hemoglobin on {latest['report_date']} was "
                    f"{latest['value_canonical']} {latest['unit_normalized']} ({latest['status']})."
                )
            else:
                text = "No verified Hemoglobin history was found."

        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text=text)])
        )


def _seed_user_with_hb(repo: ReportRepository, user_id: str) -> tuple[int, int]:
    repo.create_user(user_id, f"{user_id}@example.com", user_id, "hash")

    def _ing(h: str) -> IngestedReport:
        return IngestedReport(
            file_name=f"{h}.pdf",
            file_hash=h,
            page_texts=["Report"],
            raw_rows=[],
            metadata=ReportMetadata(
                report_date=LabeledDate(
                    value=datetime.date(2026, 1, 1), label="Date", is_ambiguous=False
                ),
                lab_name="City Lab",
                page_count=1,
            ),
        )

    def _hb(val: float, status: ResultStatus) -> ParsedResult:
        return ParsedResult(
            original_name="Hemoglobin",
            test_id="CBC_HEMOGLOBIN",
            canonical_name="Hemoglobin",
            value=val,
            value_text=str(val),
            unit="g/dL",
            unit_normalized="g/dL",
            value_canonical=val,
            reference=ParsedRange(
                low=13.0, high=17.0, range_type=RangeType.TWO_SIDED, original_text="13.0 - 17.0"
            ),
            ref_low_canonical=13.0,
            ref_high_canonical=17.0,
            status=status,
            parse_status=ParseStatus.VERIFIED,
            source=SourceInfo(
                page_number=1, position=1, method=ExtractionMethod.TABLE, raw_text="hb"
            ),
        )

    r1 = repo.save_report(
        user_id,
        _ing(f"{user_id}_h1"),
        ParseOutcome(results=[_hb(12.0, ResultStatus.LOW)], unparsed_rows=[]),
        datetime.date(2026, 1, 1),
        DateSource.PARSED,
    )
    r2 = repo.save_report(
        user_id,
        _ing(f"{user_id}_h2"),
        ParseOutcome(results=[_hb(15.0, ResultStatus.NORMAL)], unparsed_rows=[]),
        datetime.date(2026, 2, 1),
        DateSource.PARSED,
    )
    rebuild_user_memory(repo, user_id)
    return r1, r2


def test_agent_initialization_and_missing_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Root LlmAgent registers all 8 tools with zero sub-agents; missing key raises cleanly."""
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(ChatAgentConfigurationError):
        resolve_groq_api_key(Settings(_env_file=None, groq_api_key=None))

    repo = ReportRepository(tmp_path / "init.db")
    tools = build_longitudinal_tools(repo, LongitudinalQueryService(repo), "u1")
    assert len(tools) == 8
    for fn in tools:
        assert "user_id" not in inspect.signature(fn).parameters

    agent = build_longitudinal_chat_agent(tools=tools, model_name="groq/openai/gpt-oss-20b", api_key="test-key")
    assert isinstance(agent, LlmAgent)
    assert len(agent.tools) == 8
    assert not getattr(agent, "sub_agents", [])


def test_all_eight_tool_wrappers_and_user_isolation(tmp_path: Path) -> None:
    """Every deterministic tool maps to Day 3B, handles errors safely, and isolates user_id."""
    repo = ReportRepository(tmp_path / "tools.db")
    r1, r2 = _seed_user_with_hb(repo, "u1")
    _seed_user_with_hb(repo, "u2")
    qs = LongitudinalQueryService(repo)
    trace: list[dict[str, Any]] = []
    tools = {fn.__name__: fn for fn in build_longitudinal_tools(repo, qs, "u1", trace)}

    # 1. search_parameters (including ambiguity & inactive flag)
    assert tools["search_parameters"]("hemoglobin")["candidates"][0]["parameter_id"] == "CBC_HEMOGLOBIN"
    assert tools["search_parameters"]("cholesterol")["ambiguous"] is True
    # 2. get_parameter_history + invalid date safety
    hist = tools["get_parameter_history"]("CBC_HEMOGLOBIN")
    assert len(hist["observations"]) == 2
    assert all(o["report_id"] in {r1, r2} for o in hist["observations"])
    bad_date = tools["get_parameter_history"]("CBC_HEMOGLOBIN", start_date="not-a-date")
    assert bad_date["history_available"] is False
    # 3. get_latest_observations
    latest = tools["get_latest_observations"](["CBC_HEMOGLOBIN", "TSH"])
    assert latest["items"][0]["observation"]["report_id"] == r2
    assert latest["items"][1]["history_available"] is False
    # 4. compare_parameter_observations
    cmp_res = tools["compare_parameter_observations"]("CBC_HEMOGLOBIN")
    assert cmp_res["comparison"]["absolute_change"] == pytest.approx(3.0)
    assert cmp_res["comparison"]["percent_change"] == pytest.approx(25.0)
    # 5. get_user_snapshot
    snap = tools["get_user_snapshot"]()
    assert snap["items"][0]["latest_value_canonical"] == 15.0
    # 6. get_parameter_profile
    prof = tools["get_parameter_profile"]("CBC_HEMOGLOBIN")
    assert prof["times_seen"] == 2
    # 7. get_parameter_transitions
    trans = tools["get_parameter_transitions"]("CBC_HEMOGLOBIN")
    assert trans["transitions"][0]["label"] == "returned_to_normal"
    # 8. get_latest_abnormal_parameters
    abn = tools["get_latest_abnormal_parameters"]()
    assert abn["abnormal_count"] == 0


def test_grounding_validator_blocks_safety_and_ungrounded_numbers() -> None:
    """Grounding validator passes verified claims and flags hallucinated numbers/diagnoses."""
    trace = [
        {
            "tool_name": "compare_parameter_observations",
            "arguments": {"parameter_id": "CBC_HEMOGLOBIN"},
            "output": {
                "parameter_id": "CBC_HEMOGLOBIN",
                "parameter_name": "Hemoglobin",
                "current_observation": {
                    "report_date": "2026-02-01",
                    "value_canonical": 15.0,
                    "unit": "g/dL",
                    "unit_normalized": "g/dL",
                },
                "comparison": {
                    "comparable": True,
                    "absolute_change": 3.0,
                    "percent_change": 25.0,
                    "direction": "increased",
                },
            },
        }
    ]
    ok = validate_chat_response(
        "On 2026-02-01 your Hemoglobin was 15.0 g/dL, an increase of 3.0 (25.0%).",
        trace,
    )
    assert ok.status == "VALID"
    assert ok.warnings == []

    bad_num = validate_chat_response(
        "On 2026-02-01 your Hemoglobin was 99.9 g/dL (88.0%).",
        trace,
    )
    assert bad_num.status == "WARNING"
    assert len(bad_num.warnings) >= 2

    unsafe = validate_chat_response("This proves you have anemia.", trace)
    assert unsafe.status == "WARNING"
    assert "cannot provide a medical diagnosis" in unsafe.safe_response


def test_chat_api_persistence_multiturn_and_cross_user_isolation(tmp_path: Path) -> None:
    """Test persistent ADK sessions across restarts, multi-turn runner, security, and deletion."""
    db_path = tmp_path / "chat_api.db"
    app = create_app(app_settings=AppSettings(database_path=str(db_path)))

    def _fake_agent_builder(*, tools: list[Any]) -> LlmAgent:
        return LlmAgent(
            name="labbuddy_longitudinal_assistant",
            model=_ScriptedFakeLlm(),
            instruction="Test instruction",
            tools=tools,
        )

    app.dependency_overrides[get_chat_service] = lambda: LongitudinalChatService(
        repository=app.state.repository,
        session_service=app.state.chat_session_service,
        ai_settings=Settings(_env_file=None),
        agent_builder=_fake_agent_builder,
    )

    with TestClient(app) as client:
        t1 = client.post(
            "/api/v1/auth/register",
            json={"email": "u1@example.com", "password": "Password123!", "full_name": "U1"},
        ).json()["data"]["access_token"]
        t2 = client.post(
            "/api/v1/auth/register",
            json={"email": "u2@example.com", "password": "Password123!", "full_name": "U2"},
        ).json()["data"]["access_token"]
        h1 = {"Authorization": f"Bearer {t1}"}
        h2 = {"Authorization": f"Bearer {t2}"}

        u1_id = client.get("/api/v1/auth/me", headers=h1).json()["data"]["id"]
        _seed_user_with_hb_for_existing_user(app.state.repository, u1_id)

        # Create session
        s_resp = client.post("/api/v1/chat/sessions", headers=h1)
        assert s_resp.status_code == 201
        sid = s_resp.json()["data"]["session_id"]

        # Turn 1: Hemoglobin trend
        m1 = client.post(
            f"/api/v1/chat/sessions/{sid}/messages",
            headers=h1,
            json={"message": "Show my hemoglobin trend"},
        )
        assert m1.status_code == 200
        assert "15.0 g/dL" in m1.json()["data"]["reply"]
        assert m1.json()["data"]["grounding_status"] == "VALID"
        assert m1.json()["data"]["tool_provenance"][0]["tool_name"] == "get_parameter_history"

        # Turn 2: Follow-up comparison
        m2 = client.post(
            f"/api/v1/chat/sessions/{sid}/messages",
            headers=h1,
            json={"message": "Compare with the previous report"},
        )
        assert m2.status_code == 200
        assert "25.0%" in m2.json()["data"]["reply"]

        # Cross-user session access & deletion blocked (404)
        assert client.get(f"/api/v1/chat/sessions/{sid}", headers=h2).status_code == 404
        assert (
            client.post(
                f"/api/v1/chat/sessions/{sid}/messages",
                headers=h2,
                json={"message": "Show my hemoglobin"},
            ).status_code
            == 404
        )
        assert client.delete(f"/api/v1/chat/sessions/{sid}", headers=h2).status_code == 404

        # Session survives restart (new SqliteSessionService instance on same DB)
        restarted_ss = SqliteSessionService(str(app.state.chat_session_db_path))
        import asyncio
        loaded = asyncio.run(
            restarted_ss.get_session(app_name=CHAT_APP_NAME, user_id=u1_id, session_id=sid)
        )
        assert loaded is not None
        assert len(loaded.events) >= 4
        asyncio.run(restarted_ss.close())

        # Deleting session removes chat but preserves all lab reports
        assert client.delete(f"/api/v1/chat/sessions/{sid}", headers=h1).status_code == 200
        assert len(app.state.repository.list_reports(u1_id)) == 2


def _seed_user_with_hb_for_existing_user(repo: ReportRepository, user_id: str) -> None:
    def _ing(h: str) -> IngestedReport:
        return IngestedReport(
            file_name=f"{h}.pdf",
            file_hash=h,
            page_texts=["Report"],
            raw_rows=[],
            metadata=ReportMetadata(
                report_date=LabeledDate(
                    value=datetime.date(2026, 1, 1), label="Date", is_ambiguous=False
                ),
                lab_name="City Lab",
                page_count=1,
            ),
        )

    def _hb(val: float, status: ResultStatus) -> ParsedResult:
        return ParsedResult(
            original_name="Hemoglobin",
            test_id="CBC_HEMOGLOBIN",
            canonical_name="Hemoglobin",
            value=val,
            value_text=str(val),
            unit="g/dL",
            unit_normalized="g/dL",
            value_canonical=val,
            reference=ParsedRange(
                low=13.0, high=17.0, range_type=RangeType.TWO_SIDED, original_text="13.0 - 17.0"
            ),
            ref_low_canonical=13.0,
            ref_high_canonical=17.0,
            status=status,
            parse_status=ParseStatus.VERIFIED,
            source=SourceInfo(
                page_number=1, position=1, method=ExtractionMethod.TABLE, raw_text="hb"
            ),
        )

    repo.save_report(
        user_id,
        _ing("s_h1"),
        ParseOutcome(results=[_hb(12.0, ResultStatus.LOW)], unparsed_rows=[]),
        datetime.date(2026, 1, 1),
        DateSource.PARSED,
    )
    repo.save_report(
        user_id,
        _ing("s_h2"),
        ParseOutcome(results=[_hb(15.0, ResultStatus.NORMAL)], unparsed_rows=[]),
        datetime.date(2026, 2, 1),
        DateSource.PARSED,
    )
    rebuild_user_memory(repo, user_id)


@pytest.mark.skipif(
    not os.environ.get("GROQ_API_KEY"),
    reason="GROQ_API_KEY is not set; skipping live Groq conversational test.",
)
def test_live_groq_conversational_turn(tmp_path: Path) -> None:
    """Optional live Groq ADK tool-calling test when GROQ_API_KEY is configured."""
    import asyncio

    repo = ReportRepository(tmp_path / "live_chat.db")
    _seed_user_with_hb(repo, "u_live")
    ss = SqliteSessionService(str(tmp_path / "live_sessions.db"))
    svc = LongitudinalChatService(
        repository=repo,
        session_service=ss,
        ai_settings=Settings(_env_file=None, groq_api_key=os.environ["GROQ_API_KEY"]),
    )
    sess = asyncio.run(svc.create_session("u_live"))
    res = asyncio.run(svc.send_message("u_live", sess.session_id, "What is my latest hemoglobin?"))
    assert "15" in res.reply

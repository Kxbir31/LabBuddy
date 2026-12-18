"""Day 5 tests for P1-4 (ADK multi-turn grounding isolation) and P1-3 (Groq/LiteLLM reliability)."""

import asyncio
import datetime
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from google.adk.agents import LlmAgent
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types
from pydantic import Field

from agents import explanation_agent
from agents.explanation_agent import ExplanationApiError, generate_explanation
from agents.explanation_pipeline import GenerationSource, run_explanation_pipeline
from agents.explanation_schemas import (
    ObservationContext,
    ReportExplanationContext,
)
from agents.explanation_schemas import (
    TestExplanationContext as ExplanationTestContext,
)
from agents.llm_reliability import (
    ReliableGroqLlm,
    is_retryable_llm_error,
    validate_fallback_groq_model,
    validate_groq_model,
)
from app.config import AppSettings
from app.dependencies import get_chat_service
from app.exceptions import ConflictError, ProcessingError
from app.main import create_app
from config.settings import Settings
from database.models import DateSource
from database.repository import ReportRepository
from memory.memory_service import rebuild_user_memory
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


def _seed_hb_user(repo: ReportRepository, user_id: str) -> None:
    if repo.get_user_by_id(user_id) is None:
        repo.create_user(user_id, f"{user_id}@example.com", user_id.title(), "hash")

    def _ing(fh: str) -> IngestedReport:
        return IngestedReport(
            file_name=f"{fh}.pdf",
            file_hash=fh,
            page_texts=["Lab Report"],
            raw_rows=[],
            metadata=ReportMetadata(
                report_date=LabeledDate(
                    value=datetime.date(2026, 1, 1), label="Date", is_ambiguous=False
                ),
                lab_name="City Lab",
                page_count=1,
            ),
        )

    def _res(val: float, st: ResultStatus) -> ParsedResult:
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
            status=st,
            parse_status=ParseStatus.VERIFIED,
            review_reasons=[],
            source=SourceInfo(
                page_number=1, position=1, method=ExtractionMethod.TABLE, raw_text="Hb"
            ),
        )

    repo.save_report(
        user_id,
        _ing(f"{user_id}_1"),
        ParseOutcome(results=[_res(12.0, ResultStatus.LOW)], unparsed_rows=[]),
        datetime.date(2026, 1, 1),
        DateSource.PARSED,
        rebuild_memory=True,
    )
    repo.save_report(
        user_id,
        _ing(f"{user_id}_2"),
        ParseOutcome(results=[_res(15.0, ResultStatus.NORMAL)], unparsed_rows=[]),
        datetime.date(2026, 2, 1),
        DateSource.PARSED,
        rebuild_memory=True,
    )
    rebuild_user_memory(repo, user_id)


def _flatten_contents(contents: list[types.Content]) -> list[str]:
    texts: list[str] = []
    for c in contents:
        for p in c.parts or []:
            if getattr(p, "text", None):
                texts.append(p.text)
    return texts


class _ContaminationCheckingFakeLlm(BaseLlm):
    """Records every LlmRequest.contents and can emit ungrounded replies on scripted turns."""

    model: str = "fake-grounding-llm"
    recorded_histories: list[list[str]] = Field(default_factory=list)
    bad_turns: set[int] = Field(default_factory=lambda: {1})
    turn_counter: int = 0

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        last = llm_request.contents[-1] if llm_request.contents else None
        has_tool_resp = bool(
            last and last.parts and any(getattr(p, "function_response", None) for p in last.parts)
        )
        if not has_tool_resp:
            self.turn_counter += 1
            self.recorded_histories.append(_flatten_contents(llm_request.contents))
            call = types.FunctionCall(
                id=f"call_{self.turn_counter}",
                name="get_parameter_history",
                args={"parameter_id": "CBC_HEMOGLOBIN"},
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part(function_call=call)])
            )
            return

        if self.turn_counter in self.bad_turns:
            # Emit a blatantly unsupported numerical claim on bad turns.
            bad_num = f"{99.0 + self.turn_counter:.1f}"
            text = f"On 2026-02-01 your Hemoglobin was {bad_num} g/dL."
        else:
            text = "On 2026-02-01 your Hemoglobin was 15.0 g/dL (NORMAL)."
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=text)]))


# --- P1-4: ADK Multi-Turn Grounding Contamination Regression Tests ---


def test_multiturn_grounding_contamination_prevented_across_restarts_and_users(
    tmp_path: Path,
) -> None:
    """P1-4: Ungrounded model replies are excluded from Turn 2 & Turn 3 LLM context across restarts."""
    db_path = tmp_path / "clin.db"
    chat_db_path = tmp_path / "chat_sessions.db"

    app = create_app(AppSettings(_env_file=None, database_path=str(db_path), environment="test"))
    fake_llm_a = _ContaminationCheckingFakeLlm(bad_turns={1, 2})
    fake_llm_b = _ContaminationCheckingFakeLlm(bad_turns=set())

    def _make_svc(llm_instance: _ContaminationCheckingFakeLlm) -> LongitudinalChatService:
        def _builder(*, tools: list[Any]) -> LlmAgent:
            return LlmAgent(
                name="labbuddy_longitudinal_assistant",
                model=llm_instance,
                instruction="Test",
                tools=tools,
            )

        return LongitudinalChatService(
            repository=app.state.repository,
            session_service=app.state.chat_session_service,
            ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
            agent_builder=_builder,
        )

    app.dependency_overrides[get_chat_service] = lambda: _make_svc(fake_llm_a)

    with TestClient(app, raise_server_exceptions=False) as client:
        reg_a = client.post(
            "/api/v1/auth/register",
            json={"email": "alice@example.com", "password": "Password123!", "full_name": "Alice"},
        ).json()["data"]
        reg_b = client.post(
            "/api/v1/auth/register",
            json={"email": "bob@example.com", "password": "Password123!", "full_name": "Bob"},
        ).json()["data"]
        uid_a = reg_a["user"]["id"]
        uid_b = reg_b["user"]["id"]
        _seed_hb_user(app.state.repository, uid_a)
        _seed_hb_user(app.state.repository, uid_b)
        h_a = {"Authorization": f"Bearer {reg_a['access_token']}"}
        h_b = {"Authorization": f"Bearer {reg_b['access_token']}"}

        sa = client.post("/api/v1/chat/sessions", headers=h_a).json()["data"]["session_id"]

        # Turn 1: Agent emits 100.0 g/dL -> WARNING; user gets deterministic safe reply (15.0).
        t1 = client.post(
            f"/api/v1/chat/sessions/{sa}/messages",
            headers=h_a,
            json={"message": "What is my hemoglobin history?"},
        ).json()["data"]
        assert t1["grounding_status"] == "WARNING"
        assert "100.0" not in t1["reply"]
        assert "15.0" in t1["reply"]

        # Turn 2: Consecutive grounding failure (101.0 g/dL) -> Turn 2 LLM context must NOT contain 100.0!
        t2 = client.post(
            f"/api/v1/chat/sessions/{sa}/messages",
            headers=h_a,
            json={"message": "What was my latest hemoglobin?"},
        ).json()["data"]
        assert t2["grounding_status"] == "WARNING"
        assert "101.0" not in t2["reply"]
        turn2_history_blob = "\n".join(fake_llm_a.recorded_histories[1])
        assert "100.0" not in turn2_history_blob
        assert "Verified laboratory summary from your records" in turn2_history_blob

        # Simulate application restart: new SqliteSessionService + new LongitudinalChatService.
        restarted_ss = SqliteSessionService(str(app.state.chat_session_db_path))
        restarted_svc = LongitudinalChatService(
            repository=app.state.repository,
            session_service=restarted_ss,
            ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
            agent_builder=lambda *, tools: LlmAgent(
                name="labbuddy_longitudinal_assistant",
                model=fake_llm_a,
                instruction="Test",
                tools=tools,
            ),
        )
        # Turn 3 after restart: model receives neither 100.0 nor 101.0, and produces VALID reply.
        t3 = asyncio.run(
            restarted_svc.send_message(uid_a, sa, "Confirm my latest hemoglobin value.")
        )
        assert t3.grounding_status == "VALID"
        assert "15.0 g/dL" in t3.reply
        turn3_history_blob = "\n".join(fake_llm_a.recorded_histories[2])
        assert "100.0" not in turn3_history_blob
        assert "101.0" not in turn3_history_blob

        # API session detail matches sanitized history.
        detail = client.get(f"/api/v1/chat/sessions/{sa}", headers=h_a).json()["data"]
        all_texts = "\n".join(m["content"] for m in detail["messages"])
        assert "100.0" not in all_texts
        assert "101.0" not in all_texts

        # Bob's session remains completely isolated from Alice's session.
        app.dependency_overrides[get_chat_service] = lambda: _make_svc(fake_llm_b)
        sb = client.post("/api/v1/chat/sessions", headers=h_b).json()["data"]["session_id"]
        tb = client.post(
            f"/api/v1/chat/sessions/{sb}/messages",
            headers=h_b,
            json={"message": "What is my hemoglobin?"},
        ).json()["data"]
        assert tb["grounding_status"] == "VALID"
        assert client.get(f"/api/v1/chat/sessions/{sa}", headers=h_b).status_code == 404
        asyncio.run(restarted_ss.close())


def test_concurrent_session_override_raises_conflict_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent StaleSessionError during safe_overrides append maps cleanly to ConflictError."""
    from google.adk.errors._stale_session_error import StaleSessionError

    repo = ReportRepository(tmp_path / "conc.db")
    _seed_hb_user(repo, "u1")
    ss = SqliteSessionService(str(tmp_path / "conc_chat.db"))
    fake_llm = _ContaminationCheckingFakeLlm(bad_turns={1})

    svc = LongitudinalChatService(
        repository=repo,
        session_service=ss,
        ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
        agent_builder=lambda *, tools: LlmAgent(
            name="labbuddy_longitudinal_assistant",
            model=fake_llm,
            instruction="Test",
            tools=tools,
        ),
    )
    sess = asyncio.run(svc.create_session("u1"))

    orig_append = svc.session_service.append_event
    append_calls = 0

    async def _stale_on_override(session: Any, event: Any) -> Any:
        nonlocal append_calls
        append_calls += 1
        if event.author == "system":
            raise StaleSessionError("concurrent update")
        return await orig_append(session, event)

    monkeypatch.setattr(svc.session_service, "append_event", _stale_on_override)
    with pytest.raises(ConflictError):
        asyncio.run(svc.send_message("u1", sess.session_id, "What is my hemoglobin?"))
    assert append_calls >= 2
    asyncio.run(ss.close())


# --- P1-3: Groq & LiteLLM Reliability Tests (Deterministic Mocked Clients) ---


class _ScriptedClient(BaseLlm):
    """Deterministic BaseLlm driven by a list of callables/exceptions/LlmResponses."""

    model: str = "mock-client"
    outcomes: list[Any] = Field(default_factory=list)
    calls: int = 0

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        idx = self.calls
        self.calls += 1
        action = self.outcomes[idx] if idx < len(self.outcomes) else self.outcomes[-1]
        if isinstance(action, BaseException):
            raise action
        if callable(action):
            res = action(llm_request)
            if asyncio.iscoroutine(res):
                res = await res
            yield res
            return
        yield action


def _ok_response(text: str) -> LlmResponse:
    return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=text)]))


def _make_req() -> LlmRequest:
    return LlmRequest(contents=[types.Content(role="user", parts=[types.Part(text="Hi")])])


def _http_resp(status_code: int, headers: dict[str, str] | None = None) -> httpx.Response:
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    return httpx.Response(status_code, headers=headers or {}, request=req)


def test_model_and_fallback_validation() -> None:
    """Validate Groq prefix, provider resolution, and fallback safety."""
    assert validate_groq_model("groq/openai/gpt-oss-20b") == "groq/openai/gpt-oss-20b"
    with pytest.raises(ValueError):
        validate_groq_model("openai/gpt-4o")
    with pytest.raises(ValueError):
        validate_groq_model("groq/")

    assert (
        validate_fallback_groq_model("groq/openai/gpt-oss-120b", "groq/openai/gpt-oss-20b")
        == "groq/openai/gpt-oss-120b"
    )
    assert validate_fallback_groq_model("groq/openai/gpt-oss-20b", "groq/openai/gpt-oss-20b") is None
    assert validate_fallback_groq_model("openai/gpt-4o", "groq/openai/gpt-oss-20b") is None
    assert validate_fallback_groq_model("groq/nonexistent-model-xyz", "groq/openai/gpt-oss-20b") is None


def test_error_classification_retryable_vs_permanent() -> None:
    """Transient 429/5xx/timeout/connection errors retry; auth and bad-request errors do not."""
    import litellm
    assert is_retryable_llm_error(
        litellm.RateLimitError(
            message="429", llm_provider="groq", model="groq/openai/gpt-oss-20b", response=_http_resp(429)
        )
    )
    assert is_retryable_llm_error(
        litellm.Timeout(message="timeout", model="groq/openai/gpt-oss-20b", llm_provider="groq")
    )
    assert is_retryable_llm_error(
        litellm.APIConnectionError(
            message="conn", llm_provider="groq", model="groq/openai/gpt-oss-20b"
        )
    )
    assert is_retryable_llm_error(
        litellm.InternalServerError(
            message="500", llm_provider="groq", model="groq/openai/gpt-oss-20b", response=_http_resp(500)
        )
    )
    assert not is_retryable_llm_error(
        litellm.AuthenticationError(
            message="401", llm_provider="groq", model="groq/openai/gpt-oss-20b", response=_http_resp(401)
        )
    )
    assert not is_retryable_llm_error(
        litellm.BadRequestError(
            message="400", llm_provider="groq", model="groq/openai/gpt-oss-20b", response=_http_resp(400)
        )
    )
    assert not is_retryable_llm_error(asyncio.CancelledError())


@pytest.mark.parametrize(
    "exc_kind",
    ["rate_limit", "timeout", "server_error", "connection_error"],
)
def test_reliable_groq_llm_retries_transient_errors_and_respects_retry_after(
    exc_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Transient errors retry up to budget with bounded sleep/Retry-After and succeed."""
    import litellm

    if exc_kind == "rate_limit":
        exc: BaseException = litellm.RateLimitError(
            message="429",
            llm_provider="groq",
            model="groq/openai/gpt-oss-20b",
            response=_http_resp(429, {"Retry-After": "0.02"}),
        )
    elif exc_kind == "timeout":
        exc = litellm.Timeout(
            message="timeout", model="groq/openai/gpt-oss-20b", llm_provider="groq"
        )
    elif exc_kind == "server_error":
        exc = litellm.InternalServerError(
            message="503",
            llm_provider="groq",
            model="groq/openai/gpt-oss-20b",
            response=_http_resp(503),
        )
    else:
        exc = litellm.APIConnectionError(
            message="conn", llm_provider="groq", model="groq/openai/gpt-oss-20b"
        )
    expected_calls = 2
    sleeps: list[float] = []

    async def _fake_sleep(secs: float) -> None:
        sleeps.append(secs)

    monkeypatch.setattr("agents.llm_reliability.asyncio.sleep", _fake_sleep)
    primary = _ScriptedClient(outcomes=[exc, _ok_response("Recovered")])
    llm = ReliableGroqLlm(
        model="groq/openai/gpt-oss-20b",
        fallback_model="groq/openai/gpt-oss-120b",
        max_retries=2,
        retry_base_delay_seconds=0.05,
        retry_max_delay_seconds=0.2,
        llm_factory=lambda _m: primary,
    )

    async def _run() -> list[LlmResponse]:
        return [r async for r in llm.generate_content_async(_make_req())]

    res = asyncio.run(_run())
    assert len(res) == 1
    assert res[0].content.parts[0].text == "Recovered"
    assert primary.calls == expected_calls
    assert len(sleeps) == 1 and sleeps[0] <= 0.2


@pytest.mark.parametrize("err_kind", ["auth", "bad_request"])
def test_reliable_groq_llm_does_not_retry_or_fallback_on_auth_or_bad_request(
    err_kind: str,
) -> None:
    """Authentication and invalid-request errors fail immediately without retry or fallback."""
    import litellm

    permanent_exc: BaseException = (
        litellm.AuthenticationError(
            message="bad key",
            llm_provider="groq",
            model="groq/openai/gpt-oss-20b",
            response=_http_resp(401),
        )
        if err_kind == "auth"
        else litellm.BadRequestError(
            message="bad req",
            llm_provider="groq",
            model="groq/openai/gpt-oss-20b",
            response=_http_resp(400),
        )
    )
    clients: dict[str, _ScriptedClient] = {
        "groq/openai/gpt-oss-20b": _ScriptedClient(outcomes=[permanent_exc]),
        "groq/openai/gpt-oss-120b": _ScriptedClient(outcomes=[_ok_response("ShouldNotRun")]),
    }
    llm = ReliableGroqLlm(
        model="groq/openai/gpt-oss-20b",
        fallback_model="groq/openai/gpt-oss-120b",
        max_retries=2,
        llm_factory=lambda m: clients[m],
    )

    async def _run() -> None:
        async for _ in llm.generate_content_async(_make_req()):
            pass

    with pytest.raises(type(permanent_exc)):
        asyncio.run(_run())
    assert clients["groq/openai/gpt-oss-20b"].calls == 1
    assert clients["groq/openai/gpt-oss-120b"].calls == 0


def test_reliable_groq_llm_fallback_success_and_exhaustion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exhausting primary retries activates validated fallback once; fallback failure propagates."""
    import litellm

    monkeypatch.setattr("agents.llm_reliability.asyncio.sleep", lambda _s: asyncio.sleep(0))

    err500 = litellm.InternalServerError(
        message="500",
        llm_provider="groq",
        model="groq/openai/gpt-oss-20b",
        response=_http_resp(500),
    )

    # 1) Fallback succeeds after primary exhausts max_retries=1 (2 primary calls + 1 fallback call).
    clients_ok = {
        "groq/openai/gpt-oss-20b": _ScriptedClient(outcomes=[err500, err500]),
        "groq/openai/gpt-oss-120b": _ScriptedClient(outcomes=[_ok_response("Fallback ok")]),
    }
    llm_ok = ReliableGroqLlm(
        model="groq/openai/gpt-oss-20b",
        fallback_model="groq/openai/gpt-oss-120b",
        max_retries=1,
        retry_base_delay_seconds=0.0,
        llm_factory=lambda m: clients_ok[m],
    )
    out = asyncio.run(
        llm_ok._invoke_once(llm_ok, _make_req(), False)  # noqa: SLF001
    )
    assert out[0].content.parts[0].text == "Fallback ok"
    assert llm_ok._last_model_used == "groq/openai/gpt-oss-120b"
    assert clients_ok["groq/openai/gpt-oss-20b"].calls == 2
    assert clients_ok["groq/openai/gpt-oss-120b"].calls == 1

    # 2) Fallback failure raises cleanly without infinite retry.
    clients_fail = {
        "groq/openai/gpt-oss-20b": _ScriptedClient(outcomes=[err500, err500]),
        "groq/openai/gpt-oss-120b": _ScriptedClient(outcomes=[err500]),
    }
    llm_fail = ReliableGroqLlm(
        model="groq/openai/gpt-oss-20b",
        fallback_model="groq/openai/gpt-oss-120b",
        max_retries=1,
        retry_base_delay_seconds=0.0,
        llm_factory=lambda m: clients_fail[m],
    )
    with pytest.raises(litellm.InternalServerError):
        asyncio.run(llm_fail._invoke_once(llm_fail, _make_req(), False))
    assert clients_fail["groq/openai/gpt-oss-120b"].calls == 1


def test_reliable_groq_llm_cancellation_and_explanation_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation propagates cleanly; explanation workflow timeout triggers deterministic fallback."""
    cancel_client = _ScriptedClient(outcomes=[asyncio.CancelledError()])
    llm = ReliableGroqLlm(
        model="groq/openai/gpt-oss-20b",
        max_retries=2,
        llm_factory=lambda _m: cancel_client,
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(llm._invoke_once(llm, _make_req(), False))
    assert cancel_client.calls == 1

    # Explanation timeout -> ExplanationApiError -> deterministic fallback in pipeline.
    async def _slow_runner(_wf: object, _prompt: str) -> object:
        await asyncio.sleep(1.0)
        return {"findings": []}

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", _slow_runner)
    ctx = ReportExplanationContext(
        user_id="u1",
        tests=[
            ExplanationTestContext(
                test_id="CBC_HEMOGLOBIN",
                display_name="Hemoglobin",
                observations=[
                    ObservationContext(
                        report_id=1,
                        report_date=datetime.date(2026, 1, 10),
                        lab_name="City Lab",
                        original_name="Hemoglobin",
                        value=14.0,
                        value_canonical=14.0,
                        unit="g/dL",
                        unit_normalized="g/dL",
                        ref_original_text="13.0 - 17.0",
                        ref_type=RangeType.TWO_SIDED,
                        ref_low_canonical=13.0,
                        ref_high_canonical=17.0,
                        ref_low_inclusive=True,
                        ref_high_inclusive=True,
                        status=ResultStatus.NORMAL,
                        lab_flag="",
                        is_lab_critical=False,
                    )
                ],
            )
        ],
    )
    fast_timeout_settings = Settings(
        _env_file=None,
        groq_api_key="test-key",
        explanation_timeout_seconds=0.02,
    )
    with pytest.raises(ExplanationApiError, match="timed out"):
        generate_explanation(ctx, settings=fast_timeout_settings)

    pipe_res = run_explanation_pipeline(ctx, settings=fast_timeout_settings)
    assert pipe_res.source == GenerationSource.DETERMINISTIC_FALLBACK


def test_chat_fallback_response_still_undergoes_grounding_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fallback model responses cannot bypass chat_grounding.py validation."""
    import litellm

    monkeypatch.setattr("agents.llm_reliability.asyncio.sleep", lambda _s: asyncio.sleep(0))
    repo = ReportRepository(tmp_path / "fb_chat.db")
    _seed_hb_user(repo, "u1")
    ss = SqliteSessionService(str(tmp_path / "fb_sess.db"))

    err429 = litellm.RateLimitError(
        message="429",
        llm_provider="groq",
        model="groq/openai/gpt-oss-20b",
        response=_http_resp(429, {"Retry-After": "0"}),
    )

    def _fallback_script(req: LlmRequest) -> LlmResponse:
        last = req.contents[-1]
        has_tool = any(getattr(p, "function_response", None) for p in last.parts)
        if not has_tool:
            return LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                id="c1",
                                name="get_latest_observations",
                                args={"parameter_ids": ["CBC_HEMOGLOBIN"]},
                            )
                        )
                    ],
                )
            )
        # Fallback tries to return an ungrounded number (88.8).
        return _ok_response("On 2026-02-01 your Hemoglobin was 88.8 g/dL.")

    clients = {
        "groq/openai/gpt-oss-20b": _ScriptedClient(outcomes=[err429, err429]),
        "groq/openai/gpt-oss-120b": _ScriptedClient(
            outcomes=[_fallback_script, _fallback_script]
        ),
    }
    reliable_llm = ReliableGroqLlm(
        model="groq/openai/gpt-oss-20b",
        fallback_model="groq/openai/gpt-oss-120b",
        max_retries=1,
        retry_base_delay_seconds=0.0,
        llm_factory=lambda m: clients[m],
    )
    svc = LongitudinalChatService(
        repository=repo,
        session_service=ss,
        ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
        agent_builder=lambda *, tools: LlmAgent(
            name="labbuddy_longitudinal_assistant",
            model=reliable_llm,
            instruction="Test",
            tools=tools,
        ),
    )
    sess = asyncio.run(svc.create_session("u1"))
    res = asyncio.run(svc.send_message("u1", sess.session_id, "Latest hemoglobin?"))
    assert res.grounding_status == "WARNING"
    assert "88.8" not in res.reply
    assert "15.0" in res.reply
    asyncio.run(ss.close())


def test_chat_service_timeout_returns_processing_error(tmp_path: Path) -> None:
    """Chat turn exceeding timeout raises ProcessingError without losing session state."""
    repo = ReportRepository(tmp_path / "to_chat.db")
    _seed_hb_user(repo, "u1")
    ss = SqliteSessionService(str(tmp_path / "to_sess.db"))

    async def _hang(_req: LlmRequest) -> LlmResponse:
        await asyncio.sleep(1.0)
        return _ok_response("late")

    slow_client = _ScriptedClient(outcomes=[_hang])
    svc = LongitudinalChatService(
        repository=repo,
        session_service=ss,
        ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
        timeout_seconds=0.03,
        agent_builder=lambda *, tools: LlmAgent(
            name="labbuddy_longitudinal_assistant",
            model=slow_client,
            instruction="Test",
            tools=tools,
        ),
    )
    sess = asyncio.run(svc.create_session("u1"))
    with pytest.raises(ProcessingError, match="timed out"):
        asyncio.run(svc.send_message("u1", sess.session_id, "Hello"))
    asyncio.run(ss.close())

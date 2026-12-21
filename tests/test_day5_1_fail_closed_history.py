"""Day 5.1 regression tests for fail-closed ADK conversation history.

Every test exercises the real installed Google ADK 2.16.0 Runner + SqliteSessionService
(via LongitudinalChatService) and inspects actual captured `LlmRequest.contents`.
"""

import asyncio
import datetime
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from google.adk.agents import BaseAgent, LlmAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.errors._stale_session_error import StaleSessionError
from google.adk.events import Event, EventActions
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.runners import Runner
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types
from pydantic import Field

from agents.adk_sessions import (
    SAFE_OVERRIDES_KEY,
    TRUSTED_MODEL_EVENT_IDS_KEY,
    FailClosedHistoryPlugin,
    SanitizedSessionService,
    get_trusted_model_event_ids,
)
from agents.longitudinal_chat_agent import CHAT_APP_NAME, ReplyFragment, ValidatedReply
from app.exceptions import ConflictError, ProcessingError
from config.settings import Settings
from database.models import DateSource
from database.repository import ReportRepository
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

    def _ing(fh: str, dt: datetime.date) -> IngestedReport:
        return IngestedReport(
            file_name=f"{fh}.pdf",
            file_hash=fh,
            page_texts=["City Lab"],
            raw_rows=[],
            metadata=ReportMetadata(
                report_date=LabeledDate(value=dt, label="Report Date", is_ambiguous=False),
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
        _ing(f"{user_id}_1", datetime.date(2026, 1, 1)),
        ParseOutcome(results=[_res(12.0, ResultStatus.LOW)], unparsed_rows=[]),
        datetime.date(2026, 1, 1),
        DateSource.PARSED,
        rebuild_memory=True,
    )
    repo.save_report(
        user_id,
        _ing(f"{user_id}_2", datetime.date(2026, 2, 1)),
        ParseOutcome(results=[_res(15.0, ResultStatus.NORMAL)], unparsed_rows=[]),
        datetime.date(2026, 2, 1),
        DateSource.PARSED,
        rebuild_memory=True,
    )


def _snapshot_contents(contents: list[types.Content]) -> list[dict[str, Any]]:
    snap: list[dict[str, Any]] = []
    for c in contents:
        parts_out: list[dict[str, Any]] = []
        for p in c.parts or []:
            entry: dict[str, Any] = {}
            if getattr(p, "text", None) is not None:
                entry["text"] = p.text
            if getattr(p, "function_call", None) is not None:
                entry["function_call"] = {
                    "id": p.function_call.id,
                    "name": p.function_call.name,
                    "args": dict(p.function_call.args or {}),
                }
            if getattr(p, "function_response", None) is not None:
                entry["function_response"] = {
                    "id": p.function_response.id,
                    "name": p.function_response.name,
                }
            parts_out.append(entry)
        snap.append({"role": c.role, "parts": parts_out})
    return snap


def _all_text(snapshot: list[dict[str, Any]]) -> str:
    texts: list[str] = []
    for msg in snapshot:
        for p in msg["parts"]:
            if "text" in p:
                texts.append(p["text"])
    return "\n".join(texts)


class _RecordingLlm(BaseLlm):
    """Deterministic BaseLlm recording every LlmRequest.contents passed after plugins."""

    model: str = "recording-fake-llm"
    captured_requests: list[list[dict[str, Any]]] = Field(default_factory=list)
    script: list[Any] = Field(default_factory=list)
    call_idx: int = 0

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        self.captured_requests.append(_snapshot_contents(llm_request.contents))
        idx = self.call_idx
        self.call_idx += 1
        step = self.script[idx] if idx < len(self.script) else self.script[-1]
        if callable(step):
            res = step(llm_request)
            if asyncio.iscoroutine(res):
                res = await res
            yield res
            return
        yield step


def _make_svc(
    repo: ReportRepository,
    ss: SqliteSessionService,
    llm: BaseLlm,
    *,
    timeout_seconds: float | None = None,
) -> LongitudinalChatService:
    return LongitudinalChatService(
        repository=repo,
        session_service=ss,
        ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
        timeout_seconds=timeout_seconds,
        agent_builder=lambda *, tools: LlmAgent(
            name="labbuddy_longitudinal_assistant",
            model=llm,
            instruction="Test instruction",
            tools=tools,
        ),
    )


def _fc_response(call_id: str, preamble_text: str | None = None) -> LlmResponse:
    parts: list[types.Part] = []
    if preamble_text is not None:
        parts.append(types.Part(text=preamble_text))
    parts.append(
        types.Part(
            function_call=types.FunctionCall(
                id=call_id,
                name="get_parameter_history",
                args={"parameter_id": "CBC_HEMOGLOBIN"},
            )
        )
    )
    return LlmResponse(content=types.Content(role="model", parts=parts))


def _text_response(text: str) -> LlmResponse:
    return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=text)]))


def test_grounded_response_approved_and_warning_overridden(tmp_path: Path) -> None:
    """Approved grounded text appears next turn; WARNING original text never appears."""
    repo = ReportRepository(tmp_path / "c1.db")
    _seed_hb_user(repo, "u1")
    ss = SqliteSessionService(str(tmp_path / "s1.db"))
    llm = _RecordingLlm(
        script=[
            _fc_response("fc_1"),
            _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL (NORMAL)."),
            _fc_response("fc_2"),
            _text_response("On 2026-02-01 your Hemoglobin was 999.9 g/dL."),
            _fc_response("fc_3"),
            _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL."),
        ]
    )
    svc = _make_svc(repo, ss, llm)
    sess = asyncio.run(svc.create_session("u1"))

    t1 = asyncio.run(svc.send_message("u1", sess.session_id, "Latest hemoglobin?"))
    assert t1.grounding_status == "VALID"

    t2 = asyncio.run(svc.send_message("u1", sess.session_id, "Check hemoglobin again."))
    assert t2.grounding_status == "WARNING"
    assert "999.9" not in t2.reply
    # Turn 2 step 1 request MUST contain approved Turn 1 text and tool events.
    t2_req = llm.captured_requests[2]
    assert "15.0 g/dL (NORMAL)" in _all_text(t2_req)
    assert any(
        "function_call" in p and p["function_call"]["id"] == "fc_1"
        for m in t2_req
        for p in m["parts"]
    )
    assert any(
        "function_response" in p and p["function_response"]["name"] == "get_parameter_history"
        for m in t2_req
        for p in m["parts"]
    )

    t3 = asyncio.run(svc.send_message("u1", sess.session_id, "Summarize hemoglobin."))
    assert t3.grounding_status == "VALID"
    t3_req = llm.captured_requests[4]
    assert "999.9" not in _all_text(t3_req)
    assert "Verified laboratory summary from your records" in _all_text(t3_req)

    # Confirm explicit trusted_model_event_ids persisted and excludes WARNING event.
    raw = asyncio.run(ss.get_session(app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.session_id))
    assert raw is not None
    trusted = get_trusted_model_event_ids(raw.state)
    overrides = raw.state.get(SAFE_OVERRIDES_KEY, {})
    assert len(trusted) == 2
    assert len(overrides) == 1
    assert not (trusted & set(overrides.keys()))
    asyncio.run(ss.close())


def test_same_invocation_tool_cycle_and_multiple_model_events(tmp_path: Path) -> None:
    """Mixed preamble text + function_call is stripped BEFORE the 2nd LLM call in the same turn."""
    repo = ReportRepository(tmp_path / "c2.db")
    _seed_hb_user(repo, "u1")
    ss = SqliteSessionService(str(tmp_path / "s2.db"))
    llm = _RecordingLlm(
        script=[
            _fc_response("fc_mixed", preamble_text="UNVALIDATED PREAMBLE 777.7 g/dL"),
            _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL (NORMAL)."),
            _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL."),
        ]
    )
    svc = _make_svc(repo, ss, llm)
    sess = asyncio.run(svc.create_session("u1"))

    t1 = asyncio.run(svc.send_message("u1", sess.session_id, "What is my hemoglobin?"))
    assert t1.grounding_status == "VALID"

    # CRITICAL: inspect the ACTUAL 2nd LlmRequest inside the SAME Runner invocation.
    step2_req = llm.captured_requests[1]
    assert "777.7" not in _all_text(step2_req)
    assert "UNVALIDATED PREAMBLE" not in _all_text(step2_req)
    # Function call and tool response MUST remain intact!
    assert any(
        "function_call" in p
        and p["function_call"]["id"] == "fc_mixed"
        and p["function_call"]["name"] == "get_parameter_history"
        for m in step2_req
        for p in m["parts"]
    )
    assert any(
        "function_response" in p and p["function_response"]["name"] == "get_parameter_history"
        for m in step2_req
        for p in m["parts"]
    )

    # Only the validated final response event ID is trusted; the mixed preamble event is NOT.
    raw = asyncio.run(ss.get_session(app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.session_id))
    assert raw is not None
    trusted = get_trusted_model_event_ids(raw.state)
    preamble_ev = next(
        ev
        for ev in raw.events
        if ev.content and ev.content.role == "model" and any(getattr(p, "function_call", None) for p in ev.content.parts)
    )
    assert preamble_ev.id not in trusted
    assert len(trusted) == 1

    # Subsequent turn also omits preamble text while keeping the function call + approved final text.
    asyncio.run(svc.send_message("u1", sess.session_id, "Repeat that."))
    t2_req = llm.captured_requests[2]
    assert "777.7" not in _all_text(t2_req)
    assert "15.0 g/dL (NORMAL)" in _all_text(t2_req)
    asyncio.run(ss.close())


def test_timeout_cancellation_and_restart_after_persisted_model_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unapproved model events persisted before timeout, cancellation, or restart stay excluded."""
    repo = ReportRepository(tmp_path / "c3.db")
    _seed_hb_user(repo, "u1")
    chat_db = tmp_path / "s3.db"
    ss = SqliteSessionService(str(chat_db))
    sess = asyncio.run(ss.create_session(app_name=CHAT_APP_NAME, user_id="u1"))

    # Persist unapproved model events simulating (a) timeout, (b) cancellation, (c) crash mid-turn.
    async def _seed_interrupted() -> None:
        s = await ss.get_session(app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.id)
        assert s is not None
        await ss.append_event(
            s, Event(author="user", content=types.Content(role="user", parts=[types.Part(text="Q1")]))
        )
        await ss.append_event(
            s,
            Event(
                author="labbuddy_longitudinal_assistant",
                content=types.Content(role="model", parts=[types.Part(text="TIMEOUT_UNVALIDATED_555.5 g/dL")]),
            ),
        )
        await ss.append_event(
            s, Event(author="user", content=types.Content(role="user", parts=[types.Part(text="Q2")]))
        )
        await ss.append_event(
            s,
            Event(
                author="labbuddy_longitudinal_assistant",
                content=types.Content(role="model", parts=[types.Part(text="CANCEL_UNVALIDATED_666.6 g/dL")]),
            ),
        )

    asyncio.run(_seed_interrupted())

    # Simulate timeout during send_message after model event persisted (no validation ran).
    llm_timeout = _RecordingLlm(script=[_text_response("LATE_TIMEOUT_444.4")])
    svc_to = _make_svc(repo, ss, llm_timeout)

    async def _timeout_wait_for(coro: Any, timeout: float | None = None) -> Any:
        # Let the inner runner persist the model event, then raise TimeoutError before validation.
        await coro
        raise asyncio.TimeoutError("simulated timeout after runner persisted event")

    monkeypatch.setattr("services.application.chat_service.asyncio.wait_for", _timeout_wait_for)
    with pytest.raises(ProcessingError, match="timed out"):
        asyncio.run(svc_to.send_message("u1", sess.id, "Q3"))

    # Simulate cancellation after runner persisted event.
    monkeypatch.undo()

    async def _cancel_wait_for(coro: Any, timeout: float | None = None) -> Any:
        await coro
        raise asyncio.CancelledError()

    llm_cancel = _RecordingLlm(script=[_text_response("LATE_CANCEL_333.3")])
    svc_cancel = _make_svc(repo, ss, llm_cancel)
    monkeypatch.setattr("services.application.chat_service.asyncio.wait_for", _cancel_wait_for)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(svc_cancel.send_message("u1", sess.id, "Q4"))
    monkeypatch.undo()
    asyncio.run(ss.close())

    # Simulate full application restart with a fresh SqliteSessionService against the same DB.
    restarted_ss = SqliteSessionService(str(chat_db))
    llm_after = _RecordingLlm(
        script=[_fc_response("fc_ok"), _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL.")]
    )
    restarted_svc = _make_svc(repo, restarted_ss, llm_after)
    res = asyncio.run(restarted_svc.send_message("u1", sess.id, "What is my hemoglobin?"))
    assert res.grounding_status == "VALID"

    req_blob = _all_text(llm_after.captured_requests[0])
    for leaked in ("555.5", "666.6", "444.4", "333.3", "TIMEOUT_UNVALIDATED", "CANCEL_UNVALIDATED"):
        assert leaked not in req_blob

    # HTTP/API history also excludes unapproved model text while preserving user messages.
    hist = asyncio.run(restarted_svc.get_session_history("u1", sess.id))
    hist_blob = "\n".join(m.content for m in hist.messages)
    for leaked in ("555.5", "666.6", "444.4", "333.3"):
        assert leaked not in hist_blob
    assert "Q1" in hist_blob and "Q2" in hist_blob
    asyncio.run(restarted_ss.close())


def test_failed_override_and_failed_trust_append_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failures persisting safe_overrides OR trusted_model_event_ids keep events untrusted."""
    repo = ReportRepository(tmp_path / "c4.db")
    _seed_hb_user(repo, "u1")
    chat_db = tmp_path / "s4.db"
    ss = SqliteSessionService(str(chat_db))
    llm = _RecordingLlm(
        script=[
            _fc_response("fc_w"),
            _text_response("On 2026-02-01 your Hemoglobin was 888.8 g/dL."),
            _fc_response("fc_v"),
            _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL."),
            _fc_response("fc_check"),
            _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL."),
        ]
    )
    svc = _make_svc(repo, ss, llm)
    sess = asyncio.run(svc.create_session("u1"))

    orig_append = svc.session_service.append_event

    async def _boom_system(session: Any, event: Any) -> Any:
        if event.author == "system":
            raise RuntimeError("simulated state persistence failure")
        return await orig_append(session, event)

    # 1) WARNING path: override append fails -> event stays untrusted (no 888.8 next turn).
    monkeypatch.setattr(svc.session_service, "append_event", _boom_system)
    with pytest.raises(ProcessingError, match="safe response override"):
        asyncio.run(svc.send_message("u1", sess.session_id, "Latest hemoglobin?"))

    # 2) VALID path: trust-state append fails -> fails closed (event NOT added to trusted IDs).
    with pytest.raises(ProcessingError, match="verified conversation state"):
        asyncio.run(svc.send_message("u1", sess.session_id, "Confirm hemoglobin."))

    monkeypatch.setattr(svc.session_service, "append_event", orig_append)

    # 3) Next turn must NOT contain 888.8 OR the unapproved VALID text from failed trust append.
    res = asyncio.run(svc.send_message("u1", sess.session_id, "Tell me hemoglobin."))
    assert res.grounding_status == "VALID"
    req_blob = _all_text(llm.captured_requests[4])
    assert "888.8" not in req_blob
    assert "15.0 g/dL" not in req_blob
    asyncio.run(ss.close())


def test_legacy_session_unapproved_model_text_excluded_tools_preserved(tmp_path: Path) -> None:
    """Legacy pre-Day-5.1 sessions without trust metadata exclude model text but keep user & tools."""
    repo = ReportRepository(tmp_path / "c5.db")
    _seed_hb_user(repo, "u1")
    chat_db = tmp_path / "s5.db"
    ss = SqliteSessionService(str(chat_db))
    sess = asyncio.run(ss.create_session(app_name=CHAT_APP_NAME, user_id="u1"))

    async def _seed_legacy() -> None:
        s = await ss.get_session(app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.id)
        assert s is not None
        assert TRUSTED_MODEL_EVENT_IDS_KEY not in s.state
        await ss.append_event(
            s, Event(author="user", content=types.Content(role="user", parts=[types.Part(text="Old question")]))
        )
        await ss.append_event(
            s,
            Event(
                author="labbuddy_longitudinal_assistant",
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(text="LEGACY_UNAPPROVED_222.2 g/dL"),
                        types.Part(
                            function_call=types.FunctionCall(
                                id="legacy_fc",
                                name="get_parameter_history",
                                args={"parameter_id": "CBC_HEMOGLOBIN"},
                            )
                        ),
                    ],
                ),
            ),
        )
        await ss.append_event(
            s,
            Event(
                author="labbuddy_longitudinal_assistant",
                content=types.Content(
                    role="user",
                    parts=[
                        types.Part(
                            function_response=types.FunctionResponse(
                                id="legacy_fc",
                                name="get_parameter_history",
                                response={"parameter_id": "CBC_HEMOGLOBIN", "observations": []},
                            )
                        )
                    ],
                ),
            ),
        )
        await ss.append_event(
            s,
            Event(
                author="labbuddy_longitudinal_assistant",
                content=types.Content(role="model", parts=[types.Part(text="LEGACY_FINAL_111.1 g/dL")]),
            ),
        )

    asyncio.run(_seed_legacy())
    llm = _RecordingLlm(
        script=[_fc_response("fc_new"), _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL.")]
    )
    svc = _make_svc(repo, ss, llm)
    res = asyncio.run(svc.send_message("u1", sess.id, "Check my hemoglobin now."))
    assert res.grounding_status == "VALID"

    req = llm.captured_requests[0]
    blob = _all_text(req)
    assert "LEGACY_UNAPPROVED_222.2" not in blob
    assert "LEGACY_FINAL_111.1" not in blob
    assert "Old question" in blob
    assert any(
        "function_call" in p and p["function_call"]["id"] == "legacy_fc"
        for m in req
        for p in m["parts"]
    )
    assert any(
        "function_response" in p and p["function_response"]["id"] == "legacy_fc"
        for m in req
        for p in m["parts"]
    )
    asyncio.run(ss.close())


def test_multi_user_isolation_and_concurrent_trust_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trust IDs never cross user/session boundaries; stale approval fails safely with ConflictError."""
    repo = ReportRepository(tmp_path / "c6.db")
    _seed_hb_user(repo, "alice")
    _seed_hb_user(repo, "bob")
    ss = SqliteSessionService(str(tmp_path / "s6.db"))

    llm_alice = _RecordingLlm(
        script=[_fc_response("fc_a"), _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL.")]
    )
    llm_bob = _RecordingLlm(
        script=[_fc_response("fc_b"), _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL.")]
    )
    svc_a = _make_svc(repo, ss, llm_alice)
    svc_b = _make_svc(repo, ss, llm_bob)

    sa = asyncio.run(svc_a.create_session("alice"))
    sb = asyncio.run(svc_b.create_session("bob"))

    assert asyncio.run(svc_a.send_message("alice", sa.session_id, "Latest Hb?")).grounding_status == "VALID"

    # Bob's session has ZERO trusted IDs from Alice.
    raw_a = asyncio.run(ss.get_session(app_name=CHAT_APP_NAME, user_id="alice", session_id=sa.session_id))
    raw_b = asyncio.run(ss.get_session(app_name=CHAT_APP_NAME, user_id="bob", session_id=sb.session_id))
    assert raw_a is not None and raw_b is not None
    assert len(get_trusted_model_event_ids(raw_a.state)) == 1
    assert get_trusted_model_event_ids(raw_b.state) == set()

    # Concurrent StaleSessionError during Bob's trust-state append -> ConflictError and remains untrusted.
    orig_append = svc_b.session_service.append_event

    async def _stale_trust(session: Any, event: Any) -> Any:
        if event.author == "system":
            raise StaleSessionError("concurrent update")
        return await orig_append(session, event)

    monkeypatch.setattr(svc_b.session_service, "append_event", _stale_trust)
    with pytest.raises(ConflictError):
        asyncio.run(svc_b.send_message("bob", sb.session_id, "Latest Hb?"))

    raw_b_after = asyncio.run(ss.get_session(app_name=CHAT_APP_NAME, user_id="bob", session_id=sb.session_id))
    assert raw_b_after is not None
    assert get_trusted_model_event_ids(raw_b_after.state) == set()
    asyncio.run(ss.close())


# ---------------------------------------------------------------------------
# Day 5.2 regression tests — exact event-level trust approval & mapping safety
# ---------------------------------------------------------------------------


class _MultiEventTurnAgent(BaseAgent):
    """Custom ADK BaseAgent yielding scripted events (including tool calls & multi-final events)."""

    name: str = "labbuddy_longitudinal_assistant"
    llm: _RecordingLlm
    tools: list[Any] = Field(default_factory=list)
    events_per_turn: list[list[dict[str, Any]]] = Field(default_factory=list)
    turn_idx: int = 0

    async def _run_async_impl(
        self, ctx: InvocationContext
    ) -> AsyncGenerator[Event, None]:
        spec_list = self.events_per_turn[self.turn_idx]
        self.turn_idx += 1
        tool_map = {fn.__name__: fn for fn in self.tools}

        for spec in spec_list:
            kind = spec["kind"]
            if kind == "tool_call":
                call_id = spec["id"]
                tname = spec["name"]
                targs = spec["args"]
                preamble = spec.get("preamble")
                parts: list[types.Part] = []
                if preamble is not None:
                    parts.append(types.Part(text=preamble))
                parts.append(
                    types.Part(
                        function_call=types.FunctionCall(
                            id=call_id, name=tname, args=targs
                        )
                    )
                )
                yield Event(
                    invocation_id=ctx.invocation_id,
                    author=self.name,
                    content=types.Content(role="model", parts=parts),
                    long_running_tool_ids=spec.get("long_running_tool_ids"),
                )
                result = tool_map[tname](**targs)
                yield Event(
                    invocation_id=ctx.invocation_id,
                    author=self.name,
                    content=types.Content(
                        role="user",
                        parts=[
                            types.Part(
                                function_response=types.FunctionResponse(
                                    id=call_id, name=tname, response=result
                                )
                            )
                        ],
                    ),
                )
            elif kind == "model_text":
                yield Event(
                    invocation_id=ctx.invocation_id,
                    author=self.name,
                    content=types.Content(
                        role="model", parts=[types.Part(text=spec["text"])]
                    ),
                    partial=spec.get("partial", False),
                    error_code=spec.get("error_code"),
                    interrupted=spec.get("interrupted", False),
                    long_running_tool_ids=spec.get("long_running_tool_ids"),
                    actions=EventActions(
                        skip_summarization=spec.get("skip_summarization", False),
                        agent_state=spec.get("agent_state"),
                        state_delta=spec.get("state_delta", {}),
                    ),
                )
            elif kind == "llm_call":
                req = LlmRequest(
                    model=self.llm.model,
                    contents=[
                        ev.content
                        for ev in ctx.session.events
                        if ev.content is not None
                    ],
                )
                # Invoke the real ADK before_model_callback plugins so FailClosedHistoryPlugin runs.
                if ctx.plugin_manager is not None:
                    from google.adk.agents.callback_context import CallbackContext as _CC

                    await ctx.plugin_manager.run_before_model_callback(
                        callback_context=_CC(ctx),
                        llm_request=req,
                    )
                async for resp in self.llm.generate_content_async(req):
                    yield Event(
                        invocation_id=ctx.invocation_id,
                        author=self.name,
                        content=resp.content,
                    )


class _MutateModelTextPlugin(BasePlugin):
    """Plugin simulating upstream content merging/transformation before fail-closed check."""

    def __init__(self, transform: Any) -> None:
        super().__init__(name="test_mutate_model_text")
        self._transform = transform

    async def before_model_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest
    ) -> LlmResponse | None:
        llm_request.contents = self._transform(llm_request.contents)
        return None


def test_day5_2_multiple_final_events_only_validated_event_approved(
    tmp_path: Path,
) -> None:
    """Scenarios 1, 2, 5, 10, 12: extra/unrelated final model event never becomes trusted."""
    repo = ReportRepository(tmp_path / "c52_1.db")
    _seed_hb_user(repo, "u1")
    chat_db = tmp_path / "s52_1.db"
    ss = SqliteSessionService(str(chat_db))
    llm = _RecordingLlm(
        script=[
            _fc_response("fc_52_t2"),
            _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL (NORMAL)."),
            _fc_response("fc_52_t3"),
            _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL."),
        ]
    )

    # Turn 1 emits: tool call -> safe final Event A -> unrelated unsafe final Event B (error_code set
    # so Event.is_final_response() is True, yet Event B is excluded from ValidatedReply.fragments).
    turn1_agent = _MultiEventTurnAgent(
        llm=llm,
        events_per_turn=[
            [
                {
                    "kind": "tool_call",
                    "id": "fc_52_t1",
                    "name": "get_parameter_history",
                    "args": {"parameter_id": "CBC_HEMOGLOBIN"},
                },
                {
                    "kind": "model_text",
                    "text": "On 2026-02-01 your Hemoglobin was 15.0 g/dL.",
                },
                {
                    "kind": "model_text",
                    "text": "Your latest hemoglobin is 100.0 g/dL.",
                    "error_code": "EXTRA_FINAL_EVENT",
                },
            ]
        ],
    )

    def _builder(*, tools: list[Any]) -> BaseAgent:
        if turn1_agent.turn_idx == 0:
            turn1_agent.tools = tools
            return turn1_agent
        return LlmAgent(
            name="labbuddy_longitudinal_assistant",
            model=llm,
            instruction="Test instruction",
            tools=tools,
        )

    svc = LongitudinalChatService(
        repository=repo,
        session_service=ss,
        ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
        agent_builder=_builder,
    )
    sess = asyncio.run(svc.create_session("u1"))

    t1 = asyncio.run(svc.send_message("u1", sess.session_id, "Latest hemoglobin?"))
    assert t1.grounding_status == "VALID"
    assert "15.0 g/dL" in t1.reply
    assert "100.0" not in t1.reply

    raw_t1 = asyncio.run(
        ss.get_session(app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.session_id)
    )
    assert raw_t1 is not None
    ev_a = next(
        ev
        for ev in raw_t1.events
        if ev.content
        and ev.content.role == "model"
        and any("15.0 g/dL" in (p.text or "") for p in ev.content.parts or [])
    )
    ev_b = next(
        ev
        for ev in raw_t1.events
        if ev.content
        and ev.content.role == "model"
        and any("100.0 g/dL" in (p.text or "") for p in ev.content.parts or [])
    )
    assert ev_b.is_final_response() is True
    trusted_after_t1 = get_trusted_model_event_ids(raw_t1.state)
    assert trusted_after_t1 == {ev_a.id}
    assert ev_b.id not in trusted_after_t1

    # Simulate restart after successful trust approval (Scenario 10).
    asyncio.run(ss.close())
    restarted_ss = SqliteSessionService(str(chat_db))
    restarted_svc = LongitudinalChatService(
        repository=repo,
        session_service=restarted_ss,
        ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
        agent_builder=lambda *, tools: LlmAgent(
            name="labbuddy_longitudinal_assistant",
            model=llm,
            instruction="Test instruction",
            tools=tools,
        ),
    )

    t2 = asyncio.run(restarted_svc.send_message("u1", sess.session_id, "Check again."))
    assert t2.grounding_status == "VALID"
    t2_req = llm.captured_requests[0]
    assert "15.0 g/dL" in _all_text(t2_req)
    assert "100.0" not in _all_text(t2_req)

    # Later turn (Scenario 12) proves Event B was never approved and never appears.
    t3 = asyncio.run(restarted_svc.send_message("u1", sess.session_id, "Summary please."))
    assert t3.grounding_status == "VALID"
    t3_req = llm.captured_requests[2]
    assert "100.0" not in _all_text(t3_req)
    assert "15.0 g/dL (NORMAL)" in _all_text(t3_req)

    raw_final = asyncio.run(
        restarted_ss.get_session(
            app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.session_id
        )
    )
    assert raw_final is not None
    trusted_final = get_trusted_model_event_ids(raw_final.state)
    assert ev_a.id in trusted_final
    assert ev_b.id not in trusted_final
    assert len(trusted_final) == 3
    asyncio.run(restarted_ss.close())


def test_day5_2_extra_persisted_final_event_absent_from_reply_stays_untrusted(
    tmp_path: Path,
) -> None:
    """Scenario 5: final model event present in session DB but absent from raw_reply is untrusted."""
    repo = ReportRepository(tmp_path / "c52_2.db")
    _seed_hb_user(repo, "u1")
    chat_db = tmp_path / "s52_2.db"
    ss = SqliteSessionService(str(chat_db))
    llm = _RecordingLlm(
        script=[
            _fc_response("fc_52_s5_2"),
            _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL."),
        ]
    )

    class _SideChannelPersistAgent(BaseAgent):
        name: str = "labbuddy_longitudinal_assistant"
        tools: list[Any] = Field(default_factory=list)
        raw_ss: Any = None
        user_id: str = "u1"
        session_id: str = ""

        async def _run_async_impl(
            self, ctx: InvocationContext
        ) -> AsyncGenerator[Event, None]:
            tool_map = {fn.__name__: fn for fn in self.tools}
            yield Event(
                invocation_id=ctx.invocation_id,
                author=self.name,
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                id="fc_52_s5_1",
                                name="get_parameter_history",
                                args={"parameter_id": "CBC_HEMOGLOBIN"},
                            )
                        )
                    ],
                ),
            )
            result = tool_map["get_parameter_history"](parameter_id="CBC_HEMOGLOBIN")
            yield Event(
                invocation_id=ctx.invocation_id,
                author=self.name,
                content=types.Content(
                    role="user",
                    parts=[
                        types.Part(
                            function_response=types.FunctionResponse(
                                id="fc_52_s5_1",
                                name="get_parameter_history",
                                response=result,
                            )
                        )
                    ],
                ),
            )
            # Persist an extra unreturned final model event directly into the Runner's session.
            extra_event = Event(
                invocation_id=ctx.invocation_id,
                author=self.name,
                content=types.Content(
                    role="model",
                    parts=[types.Part(text="EXTRA_UNRETURNED_888.8 g/dL")],
                ),
            )
            await ctx.session_service.append_event(ctx.session, extra_event)
            yield Event(
                invocation_id=ctx.invocation_id,
                author=self.name,
                content=types.Content(
                    role="model",
                    parts=[types.Part(text="On 2026-02-01 your Hemoglobin was 15.0 g/dL.")],
                ),
            )

    sess = asyncio.run(ss.create_session(app_name=CHAT_APP_NAME, user_id="u1"))
    created_holder: list[bool] = []

    def _builder(*, tools: list[Any]) -> BaseAgent:
        if not created_holder:
            created_holder.append(True)
            return _SideChannelPersistAgent(
                tools=tools, raw_ss=ss, user_id="u1", session_id=sess.id
            )
        return LlmAgent(
            name="labbuddy_longitudinal_assistant",
            model=llm,
            instruction="Test instruction",
            tools=tools,
        )

    svc = LongitudinalChatService(
        repository=repo,
        session_service=ss,
        ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
        agent_builder=_builder,
    )
    t1 = asyncio.run(svc.send_message("u1", sess.id, "Latest hemoglobin?"))
    assert t1.grounding_status == "VALID"

    raw = asyncio.run(ss.get_session(app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.id))
    assert raw is not None
    extra_ev = next(
        ev
        for ev in raw.events
        if ev.content
        and ev.content.role == "model"
        and any("EXTRA_UNRETURNED_888.8" in (p.text or "") for p in ev.content.parts or [])
    )
    good_ev = next(
        ev
        for ev in raw.events
        if ev.content
        and ev.content.role == "model"
        and any("15.0 g/dL" in (p.text or "") for p in ev.content.parts or [])
    )
    trusted = get_trusted_model_event_ids(raw.state)
    assert trusted == {good_ev.id}
    assert extra_ev.id not in trusted

    t2 = asyncio.run(svc.send_message("u1", sess.id, "Repeat latest hemoglobin."))
    assert t2.grounding_status == "VALID"
    t2_req = llm.captured_requests[0]
    assert "EXTRA_UNRETURNED_888.8" not in _all_text(t2_req)
    assert "15.0 g/dL" in _all_text(t2_req)
    asyncio.run(ss.close())


def test_day5_2_multi_fragment_validated_and_rejected_with_restart(
    tmp_path: Path,
) -> None:
    """Scenarios 3, 4, 11: multi-fragment aggregate approves all exact contributors or rejects all."""
    repo = ReportRepository(tmp_path / "c52_3.db")
    _seed_hb_user(repo, "u1")
    chat_db = tmp_path / "s52_3.db"
    ss = SqliteSessionService(str(chat_db))
    llm = _RecordingLlm(
        script=[
            _fc_response("fc_52_after_valid"),
            _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL."),
            _fc_response("fc_52_after_warn"),
            _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL."),
        ]
    )

    frag_agent = _MultiEventTurnAgent(
        llm=llm,
        events_per_turn=[
            [
                {
                    "kind": "tool_call",
                    "id": "fc_52_frag_ok",
                    "name": "get_parameter_history",
                    "args": {"parameter_id": "CBC_HEMOGLOBIN"},
                },
                {
                    "kind": "model_text",
                    "text": "On 2026-02-01 your Hemoglobin was 15.0 g/dL",
                },
                {
                    "kind": "model_text",
                    "text": "and its status was NORMAL.",
                },
            ],
            [
                {
                    "kind": "tool_call",
                    "id": "fc_52_frag_bad",
                    "name": "get_parameter_history",
                    "args": {"parameter_id": "CBC_HEMOGLOBIN"},
                },
                {
                    "kind": "model_text",
                    "text": "On 2026-01-01 your Hemoglobin was 12.0 g/dL.",
                },
                {
                    "kind": "model_text",
                    "text": "On 2026-02-01 your Hemoglobin was 100.0 g/dL.",
                },
            ],
        ],
    )
    use_frag = {"enabled": True}

    def _builder(*, tools: list[Any]) -> BaseAgent:
        if use_frag["enabled"]:
            frag_agent.tools = tools
            return frag_agent
        return LlmAgent(
            name="labbuddy_longitudinal_assistant",
            model=llm,
            instruction="Test instruction",
            tools=tools,
        )

    svc = LongitudinalChatService(
        repository=repo,
        session_service=ss,
        ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
        agent_builder=_builder,
    )
    sess = asyncio.run(svc.create_session("u1"))

    # Turn 1 (Scenario 3): valid multi-fragment reply -> BOTH contributing event IDs approved.
    t1 = asyncio.run(svc.send_message("u1", sess.session_id, "Latest Hb status?"))
    assert t1.grounding_status == "VALID"
    raw_t1 = asyncio.run(
        ss.get_session(app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.session_id)
    )
    assert raw_t1 is not None
    frag1 = next(
        ev
        for ev in raw_t1.events
        if ev.content and any("15.0 g/dL" in (p.text or "") for p in ev.content.parts or [])
    )
    frag2 = next(
        ev
        for ev in raw_t1.events
        if ev.content
        and any("status was NORMAL." in (p.text or "") for p in ev.content.parts or [])
    )
    assert get_trusted_model_event_ids(raw_t1.state) == {frag1.id, frag2.id}

    # Verify both approved fragments reach the next LLM request.
    use_frag["enabled"] = False
    t2 = asyncio.run(svc.send_message("u1", sess.session_id, "Confirm latest Hb."))
    assert t2.grounding_status == "VALID"
    t2_req_text = _all_text(llm.captured_requests[0])
    assert "On 2026-02-01 your Hemoglobin was 15.0 g/dL" in t2_req_text
    assert "and its status was NORMAL." in t2_req_text

    # Turn 3 (Scenario 4): multi-fragment aggregate with one unsupported claim -> NEITHER approved.
    use_frag["enabled"] = True
    t3 = asyncio.run(svc.send_message("u1", sess.session_id, "Compare both Hb results."))
    assert t3.grounding_status == "WARNING"
    assert "100.0" not in t3.reply

    raw_t3 = asyncio.run(
        ss.get_session(app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.session_id)
    )
    assert raw_t3 is not None
    bad_f1 = next(
        ev
        for ev in raw_t3.events
        if ev.content
        and any("2026-01-01 your Hemoglobin was 12.0 g/dL." in (p.text or "") for p in ev.content.parts or [])
    )
    bad_f2 = next(
        ev
        for ev in raw_t3.events
        if ev.content
        and any("100.0 g/dL." in (p.text or "") for p in ev.content.parts or [])
    )
    trusted_after_t3 = get_trusted_model_event_ids(raw_t3.state)
    assert bad_f1.id not in trusted_after_t3
    assert bad_f2.id not in trusted_after_t3

    # Restart after rejected multi-fragment turn (Scenario 11).
    asyncio.run(ss.close())
    restarted_ss = SqliteSessionService(str(chat_db))
    restarted_svc = LongitudinalChatService(
        repository=repo,
        session_service=restarted_ss,
        ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
        agent_builder=lambda *, tools: LlmAgent(
            name="labbuddy_longitudinal_assistant",
            model=llm,
            instruction="Test instruction",
            tools=tools,
        ),
    )
    t4 = asyncio.run(restarted_svc.send_message("u1", sess.session_id, "Latest Hb?"))
    assert t4.grounding_status == "VALID"
    t4_req_text = _all_text(llm.captured_requests[2])
    assert "100.0" not in t4_req_text
    assert "2026-01-01 your Hemoglobin was 12.0 g/dL." not in t4_req_text
    assert "Verified laboratory summary from your records" in t4_req_text
    asyncio.run(restarted_ss.close())


def test_day5_2_ambiguous_identical_mixed_merged_and_transformed_content_fails_closed(
    tmp_path: Path,
) -> None:
    """Scenarios 6, 7, 8, 9: ambiguous, identical, merged, transformed, and conflicting-FC content."""
    chat_db = tmp_path / "s52_4.db"
    ss = SqliteSessionService(str(chat_db))

    async def _run() -> None:
        # Scenario 6 & 7: Identical adjacent text events (one trusted, one untrusted) + distinct trusted/untrusted.
        s = await ss.create_session(app_name=CHAT_APP_NAME, user_id="u1")
        await ss.append_event(
            s,
            Event(
                author="user",
                content=types.Content(role="user", parts=[types.Part(text="Turn 1")]),
            ),
        )
        ev_dup_trusted = await ss.append_event(
            s,
            Event(
                author="labbuddy_longitudinal_assistant",
                content=types.Content(
                    role="model", parts=[types.Part(text="IDENTICAL_AMBIGUOUS_TEXT")]
                ),
            ),
        )
        ev_dup_untrusted = await ss.append_event(
            s,
            Event(
                author="labbuddy_longitudinal_assistant",
                content=types.Content(
                    role="model", parts=[types.Part(text="IDENTICAL_AMBIGUOUS_TEXT")]
                ),
            ),
        )
        ev_distinct_trusted = await ss.append_event(
            s,
            Event(
                author="labbuddy_longitudinal_assistant",
                content=types.Content(
                    role="model", parts=[types.Part(text="TRUSTED_DISTINCT_TEXT")]
                ),
            ),
        )
        ev_distinct_untrusted = await ss.append_event(
            s,
            Event(
                author="labbuddy_longitudinal_assistant",
                content=types.Content(
                    role="model", parts=[types.Part(text="UNTRUSTED_DISTINCT_TEXT")]
                ),
            ),
        )
        # Scenario 8: Conflicting duplicate function_call.id across two events (one trusted, one untrusted).
        ev_fc_trusted = await ss.append_event(
            s,
            Event(
                author="labbuddy_longitudinal_assistant",
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(text="CONFLICT_FC_TEXT"),
                        types.Part(
                            function_call=types.FunctionCall(
                                id="fc_dup", name="noop_tool", args={}
                            )
                        ),
                    ],
                ),
            ),
        )
        await ss.append_event(
            s,
            Event(
                author="labbuddy_longitudinal_assistant",
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(text="CONFLICT_FC_UNTRUSTED_TEXT"),
                        types.Part(
                            function_call=types.FunctionCall(
                                id="fc_dup", name="noop_tool", args={}
                            )
                        ),
                    ],
                ),
            ),
        )
        await ss.append_event(
            s,
            Event(
                author="labbuddy_longitudinal_assistant",
                content=types.Content(
                    role="user",
                    parts=[
                        types.Part(
                            function_response=types.FunctionResponse(
                                id="fc_dup", name="noop_tool", response={"ok": True}
                            )
                        )
                    ],
                ),
            ),
        )
        # Scenario 9a: Consecutive output_transcription events merged by ADK _get_contents().
        await ss.append_event(
            s,
            Event(
                author="labbuddy_longitudinal_assistant",
                output_transcription=types.Transcription(text="MERGED_TX_"),
            ),
        )
        await ss.append_event(
            s,
            Event(
                author="labbuddy_longitudinal_assistant",
                output_transcription=types.Transcription(text="UNTRUSTED_777"),
            ),
        )
        # Only approve ev_dup_trusted, ev_distinct_trusted, ev_fc_trusted (leave ev_dup_untrusted untrusted).
        await ss.append_event(
            s,
            Event(
                author="system",
                actions=EventActions(
                    state_delta={
                        TRUSTED_MODEL_EVENT_IDS_KEY: [
                            ev_dup_trusted.id,
                            ev_distinct_trusted.id,
                            ev_fc_trusted.id,
                        ]
                    }
                ),
            ),
        )

        # (A) Through RAW session service (simulating in-invocation collision where SanitizedSessionService
        # did not pre-strip ev_dup_untrusted): FailClosedHistoryPlugin MUST drop ambiguous IDENTICAL_AMBIGUOUS_TEXT,
        # drop UNTRUSTED_DISTINCT_TEXT, drop CONFLICT_FC_* text while keeping fc_dup, and drop merged transcription.
        llm_raw = _RecordingLlm(script=[_text_response("ok")])
        runner_raw = Runner(
            agent=LlmAgent(
                name="labbuddy_longitudinal_assistant",
                model=llm_raw,
                instruction="Test",
                tools=[],
            ),
            app_name=CHAT_APP_NAME,
            session_service=ss,
            plugins=[FailClosedHistoryPlugin()],
        )
        async for _ in runner_raw.run_async(
            user_id="u1",
            session_id=s.id,
            new_message=types.Content(role="user", parts=[types.Part(text="Check")]),
        ):
            pass

        raw_req = llm_raw.captured_requests[0]
        raw_blob = _all_text(raw_req)
        assert "IDENTICAL_AMBIGUOUS_TEXT" not in raw_blob
        assert "UNTRUSTED_DISTINCT_TEXT" not in raw_blob
        assert "CONFLICT_FC_TEXT" not in raw_blob
        assert "CONFLICT_FC_UNTRUSTED_TEXT" not in raw_blob
        assert "MERGED_TX_" not in raw_blob
        assert "UNTRUSTED_777" not in raw_blob
        assert "TRUSTED_DISTINCT_TEXT" in raw_blob
        assert any(
            "function_call" in p and p["function_call"]["id"] == "fc_dup"
            for m in raw_req
            for p in m["parts"]
        )
        assert any(
            "function_response" in p and p["function_response"]["id"] == "fc_dup"
            for m in raw_req
            for p in m["parts"]
        )

        # (B) Through SanitizedSessionService (cross-turn): ev_dup_untrusted is removed by exact ID,
        # so ev_dup_trusted IS unambiguously preserved.
        llm_san = _RecordingLlm(script=[_text_response("ok")])
        runner_san = Runner(
            agent=LlmAgent(
                name="labbuddy_longitudinal_assistant",
                model=llm_san,
                instruction="Test",
                tools=[],
            ),
            app_name=CHAT_APP_NAME,
            session_service=SanitizedSessionService(ss),
            plugins=[FailClosedHistoryPlugin()],
        )
        async for _ in runner_san.run_async(
            user_id="u1",
            session_id=s.id,
            new_message=types.Content(role="user", parts=[types.Part(text="Check 2")]),
        ):
            pass
        san_blob = _all_text(llm_san.captured_requests[0])
        assert san_blob.count("IDENTICAL_AMBIGUOUS_TEXT") == 1
        assert "TRUSTED_DISTINCT_TEXT" in san_blob
        assert "UNTRUSTED_DISTINCT_TEXT" not in san_blob
        assert "MERGED_TX_" not in san_blob
        assert ev_dup_untrusted.id != ev_dup_trusted.id
        assert ev_distinct_untrusted.id != ev_distinct_trusted.id

        # (C) Scenario 9b: Upstream transformed/merged model text before FailClosedHistoryPlugin fails closed.
        def _transform(contents: list[types.Content]) -> list[types.Content]:
            out: list[types.Content] = []
            for c in contents:
                if (
                    c.role == "model"
                    and c.parts
                    and any(p.text == "TRUSTED_DISTINCT_TEXT" for p in c.parts if p.text)
                ):
                    out.append(
                        types.Content(
                            role="model",
                            parts=[types.Part(text="TRUSTED_DISTINCT_TEXT TRANSFORMED")],
                        )
                    )
                else:
                    out.append(c)
            return out

        llm_tx = _RecordingLlm(script=[_text_response("ok")])
        runner_tx = Runner(
            agent=LlmAgent(
                name="labbuddy_longitudinal_assistant",
                model=llm_tx,
                instruction="Test",
                tools=[],
            ),
            app_name=CHAT_APP_NAME,
            session_service=SanitizedSessionService(ss),
            plugins=[_MutateModelTextPlugin(_transform), FailClosedHistoryPlugin()],
        )
        async for _ in runner_tx.run_async(
            user_id="u1",
            session_id=s.id,
            new_message=types.Content(role="user", parts=[types.Part(text="Check 3")]),
        ):
            pass
        tx_blob = _all_text(llm_tx.captured_requests[0])
        assert "TRANSFORMED" not in tx_blob

    asyncio.run(_run())
    asyncio.run(ss.close())


def test_day5_2_mismatched_or_incomplete_provenance_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If ValidatedReply text/IDs diverge from raw_reply or lack event IDs, zero events are trusted."""
    repo = ReportRepository(tmp_path / "c52_5.db")
    _seed_hb_user(repo, "u1")
    ss = SqliteSessionService(str(tmp_path / "s52_5.db"))
    svc = _make_svc(
        repo,
        ss,
        _RecordingLlm(
            script=[_fc_response("fc_52_p1"), _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL.")]
        ),
    )
    sess = asyncio.run(svc.create_session("u1"))

    import services.application.chat_service as chat_mod

    orig_run = chat_mod.run_chat_turn

    async def _incomplete_provenance_run(**kwargs: Any) -> tuple[str, list[dict[str, Any]]]:
        sink = kwargs.get("validated_reply_sink")
        reply, trace = await orig_run(**kwargs)
        if sink is not None:
            sink.clear()
            sink.append(
                ValidatedReply(
                    text=reply,
                    fragments=(ReplyFragment(event_id="", text=reply),),
                    provenance_complete=False,
                )
            )
        return reply, trace

    monkeypatch.setattr(chat_mod, "run_chat_turn", _incomplete_provenance_run)
    with pytest.raises(ProcessingError, match="verify approved assistant response"):
        asyncio.run(svc.send_message("u1", sess.session_id, "Latest Hb?"))

    raw = asyncio.run(ss.get_session(app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.session_id))
    assert raw is not None
    assert get_trusted_model_event_ids(raw.state) == set()
    asyncio.run(ss.close())


# ---------------------------------------------------------------------------
# Day 5.3 regression tests — ADK internal event classification hardening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "event_flags", "internal_text"),
    [
        ("skip_summarization", {"skip_summarization": True}, "INTERNAL_SKIP_999.9 g/dL"),
        (
            "long_running_tool_ids",
            {"long_running_tool_ids": {"lr_only_1"}},
            "INTERNAL_LR_888.8 g/dL",
        ),
        (
            "both_flags",
            {"skip_summarization": True, "long_running_tool_ids": {"lr_both_1"}},
            "INTERNAL_BOTH_777.7 g/dL",
        ),
    ],
)
def test_day5_3_internal_events_alone_never_enter_validated_reply_or_trust(
    tmp_path: Path,
    label: str,
    event_flags: dict[str, Any],
    internal_text: str,
) -> None:
    """Tests A, B, G: skip_summarization, long_running_tool_ids, and both are rejected."""
    from agents.longitudinal_chat_agent import run_chat_turn
    from memory.query_service import LongitudinalQueryService

    repo = ReportRepository(tmp_path / f"c53_{label}.db")
    _seed_hb_user(repo, "u1")
    chat_db = tmp_path / f"s53_{label}.db"
    ss = SqliteSessionService(str(chat_db))
    llm = _RecordingLlm(
        script=[
            _fc_response(f"fc_53_after_{label}"),
            _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL."),
        ]
    )

    internal_agent = _MultiEventTurnAgent(
        llm=llm,
        events_per_turn=[
            [{"kind": "model_text", "text": internal_text, **event_flags}],
        ],
    )
    sess = asyncio.run(ss.create_session(app_name=CHAT_APP_NAME, user_id="u1"))

    # 1) Direct Runner execution via run_chat_turn proves ValidatedReply & ReplyFragment are empty.
    sink: list[ValidatedReply] = []
    reply_text, _ = asyncio.run(
        run_chat_turn(
            repository=repo,
            query_service=LongitudinalQueryService(repo),
            session_service=ss,
            user_id="u1",
            session_id=sess.id,
            user_message="Check hemoglobin.",
            settings=Settings(_env_file=None, groq_api_key="test-key"),
            agent_builder=lambda *, tools: internal_agent,
            validated_reply_sink=sink,
        )
    )
    assert reply_text == ""
    assert len(sink) == 1
    assert sink[0].fragments == ()
    assert sink[0].source_event_ids == ()
    assert sink[0].text == ""

    raw_after_run = asyncio.run(
        ss.get_session(app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.id)
    )
    assert raw_after_run is not None
    internal_ev = next(
        ev
        for ev in raw_after_run.events
        if ev.content and any(internal_text in (p.text or "") for p in ev.content.parts or [])
    )
    # ADK still reports is_final_response() == True, yet Day 5.3 refuses to approve it.
    assert internal_ev.is_final_response() is True
    assert get_trusted_model_event_ids(raw_after_run.state) == set()

    # 2) Restart & verify next LLM request never receives the internal text.
    asyncio.run(ss.close())
    restarted_ss = SqliteSessionService(str(chat_db))
    restarted_svc = _make_svc(repo, restarted_ss, llm)
    res = asyncio.run(restarted_svc.send_message("u1", sess.id, "Latest hemoglobin?"))
    assert res.grounding_status == "VALID"
    next_req_blob = _all_text(llm.captured_requests[0])
    assert internal_text not in next_req_blob
    assert "999.9" not in next_req_blob
    assert "888.8" not in next_req_blob
    assert "777.7" not in next_req_blob

    raw_final = asyncio.run(
        restarted_ss.get_session(app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.id)
    )
    assert raw_final is not None
    assert internal_ev.id not in get_trusted_model_event_ids(raw_final.state)
    asyncio.run(restarted_ss.close())


def test_day5_3_internal_events_followed_by_normal_final_response_and_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tests C, D, E, G, H: internal events excluded while normal final response is approved."""
    import services.application.chat_service as chat_mod

    repo = ReportRepository(tmp_path / "c53_seq.db")
    _seed_hb_user(repo, "u1")
    chat_db = tmp_path / "s53_seq.db"
    ss = SqliteSessionService(str(chat_db))
    llm = _RecordingLlm(
        script=[
            _fc_response("fc_53_seq_t2"),
            _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL."),
        ]
    )

    seq_agent = _MultiEventTurnAgent(
        llm=llm,
        events_per_turn=[
            [
                {
                    "kind": "tool_call",
                    "id": "fc_53_seq_t1",
                    "name": "get_parameter_history",
                    "args": {"parameter_id": "CBC_HEMOGLOBIN"},
                },
                {
                    "kind": "model_text",
                    "text": "INTERNAL_SKIP_999.9 g/dL",
                    "skip_summarization": True,
                },
                {
                    "kind": "model_text",
                    "text": "INTERNAL_LR_888.8 g/dL",
                    "long_running_tool_ids": {"lr_seq_1"},
                },
                {
                    "kind": "model_text",
                    "text": "INTERNAL_BOTH_777.7 g/dL",
                    "skip_summarization": True,
                    "long_running_tool_ids": {"lr_seq_2"},
                },
                {
                    "kind": "model_text",
                    "text": "On 2026-02-01 your Hemoglobin was 15.0 g/dL.",
                },
            ]
        ],
    )

    captured_sinks: list[ValidatedReply] = []
    orig_run = chat_mod.run_chat_turn

    async def _spy_run(**kwargs: Any) -> tuple[str, list[dict[str, Any]]]:
        reply, trace = await orig_run(**kwargs)
        sink = kwargs.get("validated_reply_sink")
        if sink:
            captured_sinks.extend(sink)
        return reply, trace

    monkeypatch.setattr(chat_mod, "run_chat_turn", _spy_run)

    use_seq = {"enabled": True}

    def _builder(*, tools: list[Any]) -> BaseAgent:
        if use_seq["enabled"]:
            seq_agent.tools = tools
            return seq_agent
        return LlmAgent(
            name="labbuddy_longitudinal_assistant",
            model=llm,
            instruction="Test instruction",
            tools=tools,
        )

    svc = LongitudinalChatService(
        repository=repo,
        session_service=ss,
        ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
        agent_builder=_builder,
    )
    sess = asyncio.run(svc.create_session("u1"))

    t1 = asyncio.run(svc.send_message("u1", sess.session_id, "Latest hemoglobin?"))
    assert t1.grounding_status == "VALID"
    assert t1.reply == "On 2026-02-01 your Hemoglobin was 15.0 g/dL."

    raw_t1 = asyncio.run(
        ss.get_session(app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.session_id)
    )
    assert raw_t1 is not None
    normal_ev = next(
        ev
        for ev in raw_t1.events
        if ev.content and any("15.0 g/dL" in (p.text or "") for p in ev.content.parts or [])
    )
    internal_ids = {
        ev.id
        for ev in raw_t1.events
        if ev.content
        and any(
            marker in (p.text or "")
            for p in ev.content.parts or []
            for marker in ("INTERNAL_SKIP_", "INTERNAL_LR_", "INTERNAL_BOTH_")
        )
    }
    assert len(internal_ids) == 3

    # Exact ValidatedReply provenance contains ONLY the ordinary final model event.
    assert len(captured_sinks) == 1
    assert captured_sinks[0].source_event_ids == (normal_ev.id,)
    assert [f.event_id for f in captured_sinks[0].fragments] == [normal_ev.id]
    assert captured_sinks[0].text == "On 2026-02-01 your Hemoglobin was 15.0 g/dL."

    trusted_t1 = get_trusted_model_event_ids(raw_t1.state)
    assert trusted_t1 == {normal_ev.id}
    assert trusted_t1.isdisjoint(internal_ids)

    # Restart persistence (Test E): fresh SqliteSessionService excludes all internal events.
    asyncio.run(ss.close())
    use_seq["enabled"] = False
    restarted_ss = SqliteSessionService(str(chat_db))
    restarted_svc = LongitudinalChatService(
        repository=repo,
        session_service=restarted_ss,
        ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
        agent_builder=_builder,
    )
    t2 = asyncio.run(restarted_svc.send_message("u1", sess.session_id, "Confirm Hb."))
    assert t2.grounding_status == "VALID"
    t2_req_text = _all_text(llm.captured_requests[0])
    assert "15.0 g/dL" in t2_req_text
    for leaked in ("INTERNAL_SKIP_", "INTERNAL_LR_", "INTERNAL_BOTH_", "999.9", "888.8", "777.7"):
        assert leaked not in t2_req_text
    asyncio.run(restarted_ss.close())


def test_day5_3_long_running_tool_execution_preserved_without_trusting_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test F: long_running_tool_ids model text stays untrusted while tool FC/FR remain intact."""
    import services.application.chat_service as chat_mod

    repo = ReportRepository(tmp_path / "c53_lr_tool.db")
    _seed_hb_user(repo, "u1")
    chat_db = tmp_path / "s53_lr_tool.db"
    ss = SqliteSessionService(str(chat_db))
    llm = _RecordingLlm(
        script=[
            _fc_response("fc_53_lr_next"),
            _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL."),
        ]
    )

    lr_agent = _MultiEventTurnAgent(
        llm=llm,
        events_per_turn=[
            [
                {
                    "kind": "tool_call",
                    "id": "fc_lr_keep",
                    "name": "get_parameter_history",
                    "args": {"parameter_id": "CBC_HEMOGLOBIN"},
                    "preamble": "INTERNAL_LR_PREAMBLE_666.6 g/dL",
                    "long_running_tool_ids": {"fc_lr_keep"},
                },
                {
                    "kind": "model_text",
                    "text": "On 2026-02-01 your Hemoglobin was 15.0 g/dL.",
                },
            ]
        ],
    )

    captured_sinks: list[ValidatedReply] = []
    orig_run = chat_mod.run_chat_turn

    async def _spy_run(**kwargs: Any) -> tuple[str, list[dict[str, Any]]]:
        reply, trace = await orig_run(**kwargs)
        sink = kwargs.get("validated_reply_sink")
        if sink:
            captured_sinks.extend(sink)
        return reply, trace

    monkeypatch.setattr(chat_mod, "run_chat_turn", _spy_run)
    use_lr = {"enabled": True}

    def _builder(*, tools: list[Any]) -> BaseAgent:
        if use_lr["enabled"]:
            lr_agent.tools = tools
            return lr_agent
        return LlmAgent(
            name="labbuddy_longitudinal_assistant",
            model=llm,
            instruction="Test instruction",
            tools=tools,
        )

    svc = LongitudinalChatService(
        repository=repo,
        session_service=ss,
        ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
        agent_builder=_builder,
    )
    sess = asyncio.run(svc.create_session("u1"))

    t1 = asyncio.run(svc.send_message("u1", sess.session_id, "Latest hemoglobin?"))
    assert t1.grounding_status == "VALID"

    raw_t1 = asyncio.run(
        ss.get_session(app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.session_id)
    )
    assert raw_t1 is not None
    lr_ev = next(
        ev for ev in raw_t1.events if ev.long_running_tool_ids == {"fc_lr_keep"}
    )
    normal_ev = next(
        ev
        for ev in raw_t1.events
        if ev.content and any("15.0 g/dL" in (p.text or "") for p in ev.content.parts or [])
    )
    assert lr_ev.is_final_response() is True
    assert captured_sinks[0].source_event_ids == (normal_ev.id,)
    assert get_trusted_model_event_ids(raw_t1.state) == {normal_ev.id}
    assert lr_ev.id not in get_trusted_model_event_ids(raw_t1.state)

    # Restart and verify tool call, tool response, and approved text survive while preamble is stripped.
    asyncio.run(ss.close())
    use_lr["enabled"] = False
    restarted_ss = SqliteSessionService(str(chat_db))
    restarted_svc = LongitudinalChatService(
        repository=repo,
        session_service=restarted_ss,
        ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
        agent_builder=_builder,
    )
    t2 = asyncio.run(restarted_svc.send_message("u1", sess.session_id, "Repeat Hb."))
    assert t2.grounding_status == "VALID"
    t2_req = llm.captured_requests[0]
    t2_blob = _all_text(t2_req)
    assert "INTERNAL_LR_PREAMBLE" not in t2_blob
    assert "666.6" not in t2_blob
    assert "15.0 g/dL" in t2_blob
    assert any(
        "function_call" in p and p["function_call"]["id"] == "fc_lr_keep"
        for m in t2_req
        for p in m["parts"]
    )
    assert any(
        "function_response" in p and p["function_response"]["id"] == "fc_lr_keep"
        for m in t2_req
        for p in m["parts"]
    )
    asyncio.run(restarted_ss.close())


# ---------------------------------------------------------------------------
# Day 5.3.1 regression tests — ADK actions.agent_state trust hardening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "agent_state_val", "internal_text"),
    [
        ("nonempty_agent_state", {"checkpoint": "step_1"}, "AGENT_STATE_999.9 g/dL"),
        ("empty_dict_agent_state", {}, "EMPTY_AGENT_STATE_888.8 g/dL"),
    ],
)
def test_day5_3_1_agent_state_event_rejected_and_excluded_after_restart(
    tmp_path: Path,
    label: str,
    agent_state_val: dict[str, Any],
    internal_text: str,
) -> None:
    """Tests A & E: agent_state (non-empty or {}) never enters ValidatedReply, trust, or next LLM prompt."""
    from agents.longitudinal_chat_agent import run_chat_turn
    from memory.query_service import LongitudinalQueryService

    repo = ReportRepository(tmp_path / f"c531_{label}.db")
    _seed_hb_user(repo, "u1")
    chat_db = tmp_path / f"s531_{label}.db"
    ss = SqliteSessionService(str(chat_db))
    llm = _RecordingLlm(
        script=[
            _fc_response(f"fc_531_{label}"),
            _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL."),
        ]
    )
    agent_state_agent = _MultiEventTurnAgent(
        llm=llm,
        events_per_turn=[
            [{"kind": "model_text", "text": internal_text, "agent_state": agent_state_val}]
        ],
    )
    sess = asyncio.run(ss.create_session(app_name=CHAT_APP_NAME, user_id="u1"))

    sink: list[ValidatedReply] = []
    reply_text, _ = asyncio.run(
        run_chat_turn(
            repository=repo,
            query_service=LongitudinalQueryService(repo),
            session_service=ss,
            user_id="u1",
            session_id=sess.id,
            user_message="Latest hemoglobin?",
            settings=Settings(_env_file=None, groq_api_key="test-key"),
            agent_builder=lambda *, tools: agent_state_agent,
            validated_reply_sink=sink,
        )
    )
    assert reply_text == ""
    assert len(sink) == 1
    assert sink[0].fragments == ()
    assert sink[0].text == ""
    assert sink[0].source_event_ids == ()

    raw = asyncio.run(ss.get_session(app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.id))
    assert raw is not None
    as_ev = next(
        ev
        for ev in raw.events
        if ev.content and any(internal_text in (p.text or "") for p in ev.content.parts or [])
    )
    assert as_ev.is_final_response() is True
    assert as_ev.actions.agent_state == agent_state_val
    assert get_trusted_model_event_ids(raw.state) == set()

    # Restart persistence (Test E): fresh SqliteSessionService excludes agent_state text from LLM prompt.
    asyncio.run(ss.close())
    restarted_ss = SqliteSessionService(str(chat_db))
    restarted_svc = _make_svc(repo, restarted_ss, llm)
    res = asyncio.run(restarted_svc.send_message("u1", sess.id, "Check hemoglobin."))
    assert res.grounding_status == "VALID"
    next_blob = _all_text(llm.captured_requests[0])
    assert internal_text not in next_blob
    assert "999.9" not in next_blob
    assert "888.8" not in next_blob
    asyncio.run(restarted_ss.close())


def test_day5_3_1_pretrusted_agent_state_event_suppressed_by_sanitizer_and_plugin(
    tmp_path: Path,
) -> None:
    """Test B & E: stale trusted_model_event_ids cannot override agent_state exclusion."""
    chat_db = tmp_path / "s531_pretrusted.db"
    ss = SqliteSessionService(str(chat_db))

    async def _seed() -> tuple[str, str, str]:
        s = await ss.create_session(app_name=CHAT_APP_NAME, user_id="u1")
        await ss.append_event(
            s,
            Event(
                author="user",
                content=types.Content(role="user", parts=[types.Part(text="Initial Q")]),
            ),
        )
        ev_as = await ss.append_event(
            s,
            Event(
                author="labbuddy_longitudinal_assistant",
                content=types.Content(
                    role="model",
                    parts=[types.Part(text="STALE_TRUSTED_AGENT_STATE_777.7 g/dL")],
                ),
                actions=EventActions(agent_state={"cursor": "wf_step_2"}),
            ),
        )
        ev_as_mixed = await ss.append_event(
            s,
            Event(
                author="labbuddy_longitudinal_assistant",
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(text="STALE_TRUSTED_AS_MIXED_666.6 g/dL"),
                        types.Part(
                            function_call=types.FunctionCall(
                                id="fc_as_keep", name="noop_tool", args={}
                            )
                        ),
                    ],
                ),
                actions=EventActions(agent_state={}),
            ),
        )
        await ss.append_event(
            s,
            Event(
                author="labbuddy_longitudinal_assistant",
                content=types.Content(
                    role="user",
                    parts=[
                        types.Part(
                            function_response=types.FunctionResponse(
                                id="fc_as_keep", name="noop_tool", response={"ok": True}
                            )
                        )
                    ],
                ),
            ),
        )
        # Deliberately insert both agent_state event IDs into trusted_model_event_ids.
        await ss.append_event(
            s,
            Event(
                author="system",
                actions=EventActions(
                    state_delta={
                        TRUSTED_MODEL_EVENT_IDS_KEY: [ev_as.id, ev_as_mixed.id]
                    }
                ),
            ),
        )
        return s.id, ev_as.id, ev_as_mixed.id

    session_id, ev_as_id, ev_as_mixed_id = asyncio.run(_seed())

    async def _verify_both_paths(active_ss: SqliteSessionService) -> None:
        # 1) SanitizedSessionService strips text while preserving actions.agent_state and FC part.
        san_ss = SanitizedSessionService(active_ss)
        san_session = await san_ss.get_session(
            app_name=CHAT_APP_NAME, user_id="u1", session_id=session_id
        )
        assert san_session is not None
        san_as = next(ev for ev in san_session.events if ev.id == ev_as_id)
        assert san_as.content is None
        assert san_as.actions.agent_state == {"cursor": "wf_step_2"}
        san_mixed = next(ev for ev in san_session.events if ev.id == ev_as_mixed_id)
        assert san_mixed.actions.agent_state == {}
        assert san_mixed.content is not None
        assert not any(getattr(p, "text", None) for p in san_mixed.content.parts or [])
        assert any(
            getattr(p, "function_call", None) and p.function_call.id == "fc_as_keep"
            for p in san_mixed.content.parts or []
        )

        # 2) Runner via SanitizedSessionService + FailClosedHistoryPlugin excludes both texts.
        llm_san = _RecordingLlm(script=[_text_response("ok")])
        runner_san = Runner(
            agent=LlmAgent(
                name="labbuddy_longitudinal_assistant",
                model=llm_san,
                instruction="Test",
                tools=[],
            ),
            app_name=CHAT_APP_NAME,
            session_service=san_ss,
            plugins=[FailClosedHistoryPlugin()],
        )
        async for _ in runner_san.run_async(
            user_id="u1",
            session_id=session_id,
            new_message=types.Content(role="user", parts=[types.Part(text="Follow-up")]),
        ):
            pass
        san_req = llm_san.captured_requests[0]
        san_blob = _all_text(san_req)
        assert "STALE_TRUSTED_AGENT_STATE_777.7" not in san_blob
        assert "STALE_TRUSTED_AS_MIXED_666.6" not in san_blob
        assert any(
            "function_call" in p and p["function_call"]["id"] == "fc_as_keep"
            for m in san_req
            for p in m["parts"]
        )

        # 3) Runner directly against RAW session service (plugin-only) ALSO excludes both texts.
        llm_raw = _RecordingLlm(script=[_text_response("ok")])
        runner_raw = Runner(
            agent=LlmAgent(
                name="labbuddy_longitudinal_assistant",
                model=llm_raw,
                instruction="Test",
                tools=[],
            ),
            app_name=CHAT_APP_NAME,
            session_service=active_ss,
            plugins=[FailClosedHistoryPlugin()],
        )
        async for _ in runner_raw.run_async(
            user_id="u1",
            session_id=session_id,
            new_message=types.Content(role="user", parts=[types.Part(text="Follow-up raw")]),
        ):
            pass
        raw_req = llm_raw.captured_requests[0]
        raw_blob = _all_text(raw_req)
        assert "STALE_TRUSTED_AGENT_STATE_777.7" not in raw_blob
        assert "STALE_TRUSTED_AS_MIXED_666.6" not in raw_blob
        assert any(
            "function_call" in p and p["function_call"]["id"] == "fc_as_keep"
            for m in raw_req
            for p in m["parts"]
        )

    asyncio.run(_verify_both_paths(ss))
    asyncio.run(ss.close())

    # Restart verification (Test E) with fresh SqliteSessionService.
    restarted_ss = SqliteSessionService(str(chat_db))
    asyncio.run(_verify_both_paths(restarted_ss))
    asyncio.run(restarted_ss.close())


def test_day5_3_1_ordinary_final_and_benign_state_delta_remain_trusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tests C, D, E: normal final response and harmless state_delta remain eligible and trusted."""
    import services.application.chat_service as chat_mod

    repo = ReportRepository(tmp_path / "c531_ok.db")
    _seed_hb_user(repo, "u1")
    chat_db = tmp_path / "s531_ok.db"
    ss = SqliteSessionService(str(chat_db))
    llm = _RecordingLlm(
        script=[
            _fc_response("fc_531_ok_t3"),
            _text_response("On 2026-02-01 your Hemoglobin was 15.0 g/dL."),
        ]
    )

    ok_agent = _MultiEventTurnAgent(
        llm=llm,
        events_per_turn=[
            [
                {
                    "kind": "tool_call",
                    "id": "fc_531_ok_t1",
                    "name": "get_parameter_history",
                    "args": {"parameter_id": "CBC_HEMOGLOBIN"},
                },
                {
                    "kind": "model_text",
                    "text": "On 2026-02-01 your Hemoglobin was 15.0 g/dL.",
                },
            ],
            [
                {
                    "kind": "tool_call",
                    "id": "fc_531_ok_t2",
                    "name": "get_parameter_history",
                    "args": {"parameter_id": "CBC_HEMOGLOBIN"},
                },
                {
                    "kind": "model_text",
                    "text": "On 2026-01-01 your Hemoglobin was 12.0 g/dL (LOW).",
                    "state_delta": {"benign_metadata": "ok"},
                },
            ],
        ],
    )

    captured_sinks: list[ValidatedReply] = []
    orig_run = chat_mod.run_chat_turn

    async def _spy_run(**kwargs: Any) -> tuple[str, list[dict[str, Any]]]:
        reply, trace = await orig_run(**kwargs)
        sink = kwargs.get("validated_reply_sink")
        if sink:
            captured_sinks.extend(sink)
        return reply, trace

    monkeypatch.setattr(chat_mod, "run_chat_turn", _spy_run)
    use_scripted = {"enabled": True}

    def _builder(*, tools: list[Any]) -> BaseAgent:
        if use_scripted["enabled"]:
            ok_agent.tools = tools
            return ok_agent
        return LlmAgent(
            name="labbuddy_longitudinal_assistant",
            model=llm,
            instruction="Test instruction",
            tools=tools,
        )

    svc = LongitudinalChatService(
        repository=repo,
        session_service=ss,
        ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
        agent_builder=_builder,
    )
    sess = asyncio.run(svc.create_session("u1"))

    t1 = asyncio.run(svc.send_message("u1", sess.session_id, "Latest Hb?"))
    assert t1.grounding_status == "VALID"
    t2 = asyncio.run(svc.send_message("u1", sess.session_id, "Previous Hb?"))
    assert t2.grounding_status == "VALID"

    raw = asyncio.run(
        ss.get_session(app_name=CHAT_APP_NAME, user_id="u1", session_id=sess.session_id)
    )
    assert raw is not None
    ev_normal = next(
        ev
        for ev in raw.events
        if ev.content and any("15.0 g/dL" in (p.text or "") for p in ev.content.parts or [])
    )
    ev_delta = next(
        ev
        for ev in raw.events
        if ev.content and any("12.0 g/dL (LOW)" in (p.text or "") for p in ev.content.parts or [])
    )
    assert ev_delta.actions.agent_state is None
    assert ev_delta.actions.state_delta == {"benign_metadata": "ok"}
    assert get_trusted_model_event_ids(raw.state) == {ev_normal.id, ev_delta.id}
    assert captured_sinks[0].source_event_ids == (ev_normal.id,)
    assert captured_sinks[1].source_event_ids == (ev_delta.id,)

    # Restart and verify both approved texts reach the next LLM request.
    asyncio.run(ss.close())
    use_scripted["enabled"] = False
    restarted_ss = SqliteSessionService(str(chat_db))
    restarted_svc = LongitudinalChatService(
        repository=repo,
        session_service=restarted_ss,
        ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
        agent_builder=_builder,
    )
    t3 = asyncio.run(restarted_svc.send_message("u1", sess.session_id, "Summarize Hb."))
    assert t3.grounding_status == "VALID"
    t3_blob = _all_text(llm.captured_requests[0])
    assert "On 2026-02-01 your Hemoglobin was 15.0 g/dL." in t3_blob
    assert "On 2026-01-01 your Hemoglobin was 12.0 g/dL (LOW)." in t3_blob
    asyncio.run(restarted_ss.close())

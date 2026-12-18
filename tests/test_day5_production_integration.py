"""Day 5 P1-2 tests: production-path chat (all 8 tools) & explanation integration + gated live Groq."""

import asyncio
import datetime
import json
import os
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from google.adk.agents import LlmAgent
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types
from pydantic import Field

from agents import explanation_agent
from agents.explanation_agent import generate_explanation
from agents.explanation_pipeline import GenerationSource, run_explanation_pipeline
from agents.explanation_schemas import ObservationContext, ReportExplanationContext
from agents.explanation_schemas import TestExplanationContext as ExplanationTestContext
from config.settings import Settings
from database.models import DateSource
from database.repository import ReportRepository
from services.application.chat_service import LongitudinalChatService
from services.application.explanation_app_service import ExplanationAppService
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

# Captured at collection time BEFORE any lazy litellm import can invoke load_dotenv().
_LIVE_GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
_LIVE_SKIP_REASON = (
    "GROQ_API_KEY is not set in shell environment; skipping live Groq production-path test."
)


def _seed_clinical_dataset(repo: ReportRepository, user_id: str) -> tuple[int, int]:
    if repo.get_user_by_id(user_id) is None:
        repo.create_user(user_id, f"{user_id}@example.com", "Patient One", "hash")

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

    def _res(
        pid: str, name: str, val: float, unit: str, ref_low: float, ref_high: float, st: ResultStatus
    ) -> ParsedResult:
        return ParsedResult(
            original_name=name,
            test_id=pid,
            canonical_name=name,
            value=val,
            value_text=str(val),
            unit=unit,
            unit_normalized=unit,
            value_canonical=val,
            reference=ParsedRange(
                low=ref_low,
                high=ref_high,
                range_type=RangeType.TWO_SIDED,
                original_text=f"{ref_low} - {ref_high}",
            ),
            ref_low_canonical=ref_low,
            ref_high_canonical=ref_high,
            status=st,
            parse_status=ParseStatus.VERIFIED,
            review_reasons=[],
            source=SourceInfo(
                page_number=1, position=1, method=ExtractionMethod.TABLE, raw_text=f"{name} {val}"
            ),
        )

    r1 = repo.save_report(
        user_id,
        _ing("rep1", datetime.date(2026, 1, 10)),
        ParseOutcome(
            results=[
                _res("CBC_HEMOGLOBIN", "Hemoglobin", 12.0, "g/dL", 13.0, 17.0, ResultStatus.LOW),
                _res("TSH", "TSH", 2.1, "mIU/L", 0.4, 4.0, ResultStatus.NORMAL),
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 1, 10),
        DateSource.PARSED,
        rebuild_memory=True,
    )
    r2 = repo.save_report(
        user_id,
        _ing("rep2", datetime.date(2026, 2, 10)),
        ParseOutcome(
            results=[
                _res("CBC_HEMOGLOBIN", "Hemoglobin", 15.0, "g/dL", 13.0, 17.0, ResultStatus.NORMAL),
                _res("TSH", "TSH", 5.2, "mIU/L", 0.4, 4.0, ResultStatus.HIGH),
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 2, 10),
        DateSource.PARSED,
        rebuild_memory=True,
    )
    return r1, r2


class _AllEightToolsProductionFakeLlm(BaseLlm):
    """Drives the real production ADK Runner through all 8 tools across multi-turn chat."""

    model: str = "fake-prod-path-llm"
    step_tools: list[tuple[str, dict[str, Any]]] = Field(
        default_factory=lambda: [
            ("search_parameters", {"query": "hemoglobin"}),
            ("get_parameter_history", {"parameter_id": "CBC_HEMOGLOBIN"}),
            ("get_latest_observations", {"parameter_ids": ["CBC_HEMOGLOBIN", "TSH"]}),
            ("compare_parameter_observations", {"parameter_id": "CBC_HEMOGLOBIN"}),
            ("get_user_snapshot", {}),
            ("get_parameter_profile", {"parameter_id": "CBC_HEMOGLOBIN"}),
            ("get_parameter_transitions", {"parameter_id": "CBC_HEMOGLOBIN"}),
            ("get_latest_abnormal_parameters", {}),
        ]
    )
    call_cursor: int = 0

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        last = llm_request.contents[-1] if llm_request.contents else None
        tool_resps = [
            p.function_response
            for p in (last.parts if last and last.parts else [])
            if getattr(p, "function_response", None) is not None
        ]
        if not tool_resps:
            if self.call_cursor < 4:
                batch = self.step_tools[0:4] if self.call_cursor == 0 else []
                if batch:
                    self.call_cursor = 4
                    yield LlmResponse(
                        content=types.Content(
                            role="model",
                            parts=[
                                types.Part(
                                    function_call=types.FunctionCall(
                                        id=f"c_{idx}", name=name, args=args
                                    )
                                )
                                for idx, (name, args) in enumerate(batch)
                            ],
                        )
                    )
                    return
            batch2 = self.step_tools[4:8]
            self.call_cursor = 8
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                id=f"c_{idx + 4}", name=name, args=args
                            )
                        )
                        for idx, (name, args) in enumerate(batch2)
                    ],
                )
            )
            return

        names = {fr.name for fr in tool_resps}
        if "get_parameter_history" in names:
            reply = (
                "On 2026-02-10 your Hemoglobin was 15.0 g/dL (NORMAL), "
                "which increased by 3.0 g/dL (25.0%)."
            )
        else:
            reply = "On 2026-02-10 your TSH was 5.2 mIU/L (HIGH)."
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=reply)]))


def test_chat_production_path_exercises_all_eight_tools_and_persistence(
    tmp_path: Path,
) -> None:
    """P1-2A (offline): LongitudinalChatService exercises all 8 production ADK tools + SqliteSessionService."""
    repo = ReportRepository(tmp_path / "prod_chat.db")
    _seed_clinical_dataset(repo, "u_prod")
    ss = SqliteSessionService(str(tmp_path / "prod_sessions.db"))
    fake_llm = _AllEightToolsProductionFakeLlm()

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

    sess = asyncio.run(svc.create_session("u_prod"))
    turn1 = asyncio.run(
        svc.send_message("u_prod", sess.session_id, "Compare my hemoglobin results.")
    )
    assert turn1.grounding_status == "VALID"
    assert "15.0 g/dL" in turn1.reply
    assert {t.tool_name for t in turn1.tool_provenance} == {
        "search_parameters",
        "get_parameter_history",
        "get_latest_observations",
        "compare_parameter_observations",
    }

    turn2 = asyncio.run(
        svc.send_message("u_prod", sess.session_id, "What is currently abnormal in my snapshot?")
    )
    assert turn2.grounding_status == "VALID"
    assert "5.2 mIU/L" in turn2.reply
    assert {t.tool_name for t in turn2.tool_provenance} == {
        "get_user_snapshot",
        "get_parameter_profile",
        "get_parameter_transitions",
        "get_latest_abnormal_parameters",
    }

    history = asyncio.run(svc.get_session_history("u_prod", sess.session_id))
    assert len(history.messages) == 4
    asyncio.run(ss.close())


def test_explanation_production_path_structured_validation_and_safety_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-2B (offline): ExplanationAppService -> run_explanation_pipeline -> generate_explanation."""
    repo = ReportRepository(tmp_path / "prod_exp.db")
    _, r2 = _seed_clinical_dataset(repo, "u_exp")
    settings = Settings(_env_file=None, groq_api_key="test-key")
    app_svc = ExplanationAppService(repository=repo, ai_settings=settings)

    # 1) Valid structured output passes validation and persists cleanly.
    async def _valid_runner(_wf: object, prompt: str) -> object:
        payload = json.loads(prompt)
        assert len(payload["tests"]) == 2
        return {
            "findings": [
                {
                    "test_id": "CBC_HEMOGLOBIN",
                    "narrative": "On 2026-02-10 Hemoglobin was 15.0 g/dL, which is NORMAL within 13.0 - 17.0.",
                },
                {
                    "test_id": "TSH",
                    "narrative": "On 2026-02-10 TSH was 5.2 mIU/L, which is HIGH above 0.4 - 4.0. Discuss this with your clinician.",
                },
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", _valid_runner)
    view = app_svc.generate_report_explanation("u_exp", r2)
    assert view.source in {"INITIAL_GENERATION", "RETRY_GENERATION"}
    assert "5.2 mIU/L" in view.summary_text

    # 2) Unsafe diagnostic language triggers retry then safe deterministic fallback without leaking diagnosis.
    async def _unsafe_runner(_wf: object, _prompt: str) -> object:
        return {
            "findings": [
                {
                    "test_id": "CBC_HEMOGLOBIN",
                    "narrative": "Your Hemoglobin is 15.0 g/dL (NORMAL).",
                },
                {
                    "test_id": "TSH",
                    "narrative": "This proves you have hypothyroidism and should start levothyroxine.",
                },
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", _unsafe_runner)
    fallback_ctx = ReportExplanationContext(
        user_id="u_exp",
        tests=[
            ExplanationTestContext(
                test_id="TSH",
                display_name="TSH",
                observations=[
                    ObservationContext(
                        report_id=r2,
                        report_date=datetime.date(2026, 2, 10),
                        lab_name="City Lab",
                        original_name="TSH",
                        value=5.2,
                        value_canonical=5.2,
                        unit="mIU/L",
                        unit_normalized="mIU/L",
                        ref_original_text="0.4 - 4.0",
                        ref_type=RangeType.TWO_SIDED,
                        ref_low_canonical=0.4,
                        ref_high_canonical=4.0,
                        ref_low_inclusive=True,
                        ref_high_inclusive=True,
                        status=ResultStatus.HIGH,
                        lab_flag="H",
                        is_lab_critical=False,
                    )
                ],
            )
        ],
    )
    res_fb = run_explanation_pipeline(fallback_ctx, settings=settings)
    assert res_fb.source == GenerationSource.DETERMINISTIC_FALLBACK
    assert "levothyroxine" not in res_fb.response.findings[0].narrative.lower()
    assert "5.2 mIU/L" in res_fb.response.findings[0].narrative


@pytest.mark.skipif(not _LIVE_GROQ_API_KEY, reason=_LIVE_SKIP_REASON)
def test_live_groq_production_chat_multiturn_and_persistence(tmp_path: Path) -> None:
    """Live Groq verification of LongitudinalChatService + all production tools + SqliteSessionService."""
    repo = ReportRepository(tmp_path / "live_prod_chat.db")
    _seed_clinical_dataset(repo, "u_live")
    ss = SqliteSessionService(str(tmp_path / "live_prod_sessions.db"))
    svc = LongitudinalChatService(
        repository=repo,
        session_service=ss,
        ai_settings=Settings(_env_file=None, groq_api_key=_LIVE_GROQ_API_KEY),
    )

    sess = asyncio.run(svc.create_session("u_live"))
    r1 = asyncio.run(
        svc.send_message(
            "u_live",
            sess.session_id,
            "Look up Hemoglobin (CBC_HEMOGLOBIN) and tell me my latest value with unit and date.",
        )
    )
    assert len(r1.tool_provenance) >= 1
    assert "15" in r1.reply

    r2 = asyncio.run(
        svc.send_message(
            "u_live",
            sess.session_id,
            "Which parameter is currently abnormal in my latest report?",
        )
    )
    assert len(r2.tool_provenance) >= 1
    assert "tsh" in r2.reply.lower() or "5.2" in r2.reply
    asyncio.run(ss.close())


@pytest.mark.skipif(not _LIVE_GROQ_API_KEY, reason=_LIVE_SKIP_REASON)
def test_live_groq_production_explanation_pipeline(tmp_path: Path) -> None:
    """Live Groq verification of ExplanationAppService + structured ExplanationResponse."""
    repo = ReportRepository(tmp_path / "live_prod_exp.db")
    _, r2 = _seed_clinical_dataset(repo, "u_live_exp")
    app_svc = ExplanationAppService(
        repository=repo,
        ai_settings=Settings(_env_file=None, groq_api_key=_LIVE_GROQ_API_KEY),
    )
    view = app_svc.generate_report_explanation("u_live_exp", r2)
    assert view.source in {"INITIAL_GENERATION", "RETRY_GENERATION", "DETERMINISTIC_FALLBACK"}
    assert "TSH" in view.summary_text
    assert "5.2" in view.summary_text

"""Deterministic grounding validator for conversational longitudinal responses."""

import re
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel, Field

from agents.explanation_schemas import ExplanationFinding
from agents.narrative_claim_extractor import extract_finding_claims

NUMBER_PATTERN = re.compile(r"(?<![A-Za-z0-9_])([+-]?\d+(?:\.\d+)?)(\s*%)?")
ISO_DATE_PATTERN = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")


class ChatGroundingResult(BaseModel):
    """Result of validating an assistant reply against tool outputs."""

    status: str  # "VALID" or "WARNING"
    warnings: list[str] = Field(default_factory=list)
    safe_response: str


def _collect_allowed_facts(
    tool_trace: list[dict[str, Any]],
) -> tuple[list[Decimal], list[Decimal], set[str]]:
    """Recursively collect all numbers, percentages, and ISO dates from tool outputs."""
    numbers: list[Decimal] = []
    percentages: list[Decimal] = []
    dates: set[str] = set()

    def _walk(obj: Any, key_hint: str = "") -> None:
        if isinstance(obj, bool):
            return
        if isinstance(obj, (int, float)):
            try:
                dec = Decimal(str(obj))
            except InvalidOperation:
                return
            if "percent" in key_hint:
                percentages.append(dec)
            else:
                numbers.append(dec)
            return
        if isinstance(obj, str):
            for m in ISO_DATE_PATTERN.findall(obj):
                dates.add(m)
            # Also extract numeric bounds/values embedded in ref_original_text or value_text.
            if key_hint in {"ref_original_text", "value_text"}:
                for num_str, pct in NUMBER_PATTERN.findall(obj):
                    try:
                        dec = Decimal(num_str)
                        if pct:
                            percentages.append(dec)
                        else:
                            numbers.append(dec)
                    except InvalidOperation:
                        pass
            return
        if isinstance(obj, list):
            for item in obj:
                _walk(item, key_hint)
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                _walk(v, str(k))

    for entry in tool_trace:
        _walk(entry.get("output"))
    return numbers, percentages, dates


def _matches_any(val: Decimal, allowed: list[Decimal], tol: Decimal) -> bool:
    return any(abs(val - a) <= tol for a in allowed)


def validate_chat_response(
    response_text: str, tool_trace: list[dict[str, Any]]
) -> ChatGroundingResult:
    """Validate safety boundaries, numbers, percentages, and dates against tool trace."""
    warnings: list[str] = []

    # 1. Medical safety boundaries (reuse narrative_claim_extractor).
    safety_claims = extract_finding_claims(
        ExplanationFinding(test_id="CHAT", narrative=response_text)
    ).safety_claims
    if safety_claims:
        warnings.append(
            "Response contained disallowed diagnostic or prescriptive phrasing and was replaced with a safe factual summary."
        )
        return ChatGroundingResult(
            status="WARNING",
            warnings=warnings,
            safe_response=(
                "I can explain your verified laboratory measurements and historical changes, "
                "but I cannot provide a medical diagnosis or treatment recommendation. "
                "Please review these results with a qualified clinician."
            ),
        )

    if not tool_trace:
        return ChatGroundingResult(
            status="VALID", warnings=[], safe_response=response_text
        )

    allowed_nums, allowed_pcts, allowed_dates = _collect_allowed_facts(tool_trace)

    # 2. Check ISO dates mentioned in response.
    for d in ISO_DATE_PATTERN.findall(response_text):
        if d not in allowed_dates:
            warnings.append(f"Date '{d}' was not present in retrieved tool results.")

    # 3. Check percentages and measurement numbers (skipping dates and simple markdown list indices).
    stripped = ISO_DATE_PATTERN.sub(" ", response_text)
    stripped = re.sub(r"(?m)^\s*\d+\.\s+", " ", stripped)
    for num_str, pct in NUMBER_PATTERN.findall(stripped):
        try:
            dec = Decimal(num_str)
        except InvalidOperation:
            continue
        if pct:
            if not _matches_any(dec, allowed_pcts, Decimal("0.15")) and not _matches_any(
                dec, allowed_nums, Decimal("0.15")
            ):
                warnings.append(
                    f"Percentage '{num_str}%' was not found in retrieved tool results."
                )
        else:
            if not _matches_any(dec, allowed_nums, Decimal("0.01")):
                warnings.append(
                    f"Numeric value '{num_str}' was not found in retrieved tool results."
                )

    if warnings:
        return ChatGroundingResult(
            status="WARNING",
            warnings=warnings,
            safe_response=(
                response_text
                + "\n\nNote: Some figures in this summary could not be verified against the retrieved laboratory records."
            ),
        )

    return ChatGroundingResult(
        status="VALID", warnings=[], safe_response=response_text
    )

"""Parameter-aware, observation-aware deterministic grounding validator for chat."""

import datetime
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel, Field

from agents.explanation_schemas import ExplanationFinding
from agents.narrative_claim_extractor import (
    DATE_PATTERN,
    ONE_SIDED_RANGE_PATTERN,
    STATUS_PATTERNS,
    TREND_PATTERNS,
    TWO_SIDED_RANGE_PATTERN,
    UNIT_PATTERN,
    extract_finding_claims,
)
from services.range_parser import parse_reference_range
from services.report_metadata import parse_date_text
from services.result_schemas import ParsedRange, RangeType, ResultStatus
from services.test_catalog import CatalogEntry, normalize_test_name, normalize_unit_key

VALUE_UNIT_PATTERN = re.compile(
    r"""
    (?<![A-Za-z0-9_])
    (?P<num>[+-]?\d[\d,]*(?:\.\d+)?)
    (?P<pct>\s*%)?
    (?:\s*(?P<unit>(?:x\s*)?10(?:\s*[\^*]\s*[0-9]+|[⁰¹²³⁴⁵⁶⁷⁸⁹]+)\s*/\s*(?:uL|µL|μL|mm3|cumm|L)
        |(?:cells|thou|lakhs?|million|mill)\s*/\s*(?:uL|µL|μL|mm3|cumm)
        |/cumm\b|/mm3\b|/uL\b
        |(?:gm?/dL|mg/dL|mmol/L|mEq/L|mIU/L|uIU/mL|µIU/mL|μIU/mL
            |pg/mL|ng/mL|ng/dL|ug/dL|µg/dL|μg/dL|IU/L|U/L|fL|pg)\b
    ))?
    """,
    re.VERBOSE | re.IGNORECASE,
)

ANAPHORIC_CUE_PATTERN = re.compile(
    r"\b(?:it|its|this|that|previous|prior|latest|earlier|same|value|level|result|change|then)\b",
    re.IGNORECASE,
)

MISSING_HISTORY_CUE_PATTERN = re.compile(
    r"\b(?:no\s+(?:verified\s+)?(?:history|observations?|records?|results?|data)|not\s+found|missing|unavailable|clarify|which\s+(?:one|parameter)|multiple\s+parameters\s+match)\b",
    re.IGNORECASE,
)

HISTORICAL_QUERY_CUE_PATTERN = re.compile(
    r"\b(?:my|trend|history|historical|latest|recent|previous|last|compare|comparison|abnormal|high|low|normal|report|reports|result|results|level|levels|value|values|changed|change|transition|profile|snapshot)\b",
    re.IGNORECASE,
)

COUNT_CONTEXT_PATTERN = re.compile(
    r"^\s*(?:abnormal|parameter|parameters|observation|observations|report|reports|times?|consecutive|candidate|candidates|matching|result|results)\b",
    re.IGNORECASE,
)

DIRECTION_MAP = {
    "increased": "increased",
    "decreased": "decreased",
    "stable": "unchanged",
}

EXACT_TOLERANCE = Decimal("0.01")
PERCENT_TOLERANCE = Decimal("0.15")


class ChatGroundingResult(BaseModel):
    """Result of validating an assistant reply against retrieved tool evidence."""

    status: str  # "VALID" or "WARNING"
    warnings: list[str] = Field(default_factory=list)
    safe_response: str


@dataclass
class ObservationFact:
    """Authoritative values, units, date, status, and range for one observation."""

    values: list[Decimal] = field(default_factory=list)
    units: set[str] = field(default_factory=set)
    display_unit: str = ""
    report_date: datetime.date | None = None
    status: ResultStatus | None = None
    parsed_range: ParsedRange | None = None


@dataclass
class ParameterEvidence:
    """All retrieved evidence for a single canonical parameter_id."""

    parameter_id: str
    canonical_name: str
    names: set[str] = field(default_factory=set)
    observations: list[ObservationFact] = field(default_factory=list)
    abs_changes: list[Decimal] = field(default_factory=list)
    pct_changes: list[Decimal] = field(default_factory=list)
    counts: list[Decimal] = field(default_factory=list)
    allowed_statuses: set[ResultStatus] = field(default_factory=set)
    allowed_directions: set[str] = field(default_factory=set)
    allowed_units: set[str] = field(default_factory=set)
    allowed_dates: set[datetime.date] = field(default_factory=set)
    allowed_ranges: list[ParsedRange] = field(default_factory=list)
    summary_text_parts: list[str] = field(default_factory=list)
    history_available: bool = False


def _to_decimal(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return Decimal(str(val).replace(",", ""))
    except (InvalidOperation, ValueError):
        return None


def _parse_iso_date(raw: Any) -> datetime.date | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        return datetime.date.fromisoformat(raw[:10])
    except ValueError:
        return None


def _add_observation_fact(
    ev: ParameterEvidence, obs: dict[str, Any]
) -> None:
    fact = ObservationFact()
    for key in ("value", "value_canonical", "latest_value", "latest_value_canonical"):
        d = _to_decimal(obs.get(key))
        if d is not None:
            fact.values.append(d)

    for key in ("unit", "unit_normalized", "canonical_unit", "latest_unit"):
        u = obs.get(key)
        if isinstance(u, str) and u.strip():
            if not fact.display_unit and key in ("unit_normalized", "canonical_unit", "latest_unit", "unit"):
                fact.display_unit = u.strip()
            norm_u = normalize_unit_key(u)
            if norm_u:
                fact.units.add(norm_u)
                ev.allowed_units.add(norm_u)

    dt = _parse_iso_date(obs.get("report_date") or obs.get("latest_report_date"))
    if dt is not None:
        fact.report_date = dt
        ev.allowed_dates.add(dt)

    st_raw = obs.get("status")
    if isinstance(st_raw, str):
        try:
            st = ResultStatus(st_raw)
            fact.status = st
            ev.allowed_statuses.add(st)
        except ValueError:
            pass

    ref_text = obs.get("ref_original_text")
    if isinstance(ref_text, str) and ref_text.strip():
        pr = parse_reference_range(ref_text)
        fact.parsed_range = pr
        if pr.range_type not in {RangeType.MISSING, RangeType.UNPARSEABLE}:
            ev.allowed_ranges.append(pr)

    # Also allow canonical range bounds if present.
    r_low = _to_decimal(obs.get("ref_low_canonical"))
    r_high = _to_decimal(obs.get("ref_high_canonical"))
    if r_low is not None and r_high is not None:
        ev.allowed_ranges.append(
            ParsedRange(
                low=float(r_low),
                high=float(r_high),
                range_type=RangeType.TWO_SIDED,
                original_text=str(ref_text or f"{r_low}-{r_high}"),
            )
        )

    for key in ("original_name", "canonical_name", "parameter_name"):
        nm = obs.get(key)
        if isinstance(nm, str) and nm.strip():
            ev.names.add(normalize_test_name(nm))

    ev.observations.append(fact)
    ev.history_available = True


def _ensure_param(
    by_pid: dict[str, ParameterEvidence],
    pid: str,
    name: str | None = None,
) -> ParameterEvidence:
    if pid not in by_pid:
        ev = ParameterEvidence(
            parameter_id=pid,
            canonical_name=name or pid,
        )
        ev.names.add(normalize_test_name(pid))
        if name:
            ev.names.add(normalize_test_name(name))
        by_pid[pid] = ev
    elif name and by_pid[pid].canonical_name == pid:
        by_pid[pid].canonical_name = name
        by_pid[pid].names.add(normalize_test_name(name))
    return by_pid[pid]


def _build_evidence_index(
    tool_trace: list[dict[str, Any]],
) -> tuple[dict[str, ParameterEvidence], set[Decimal], set[datetime.date], list[str]]:
    """Build parameter-scoped evidence from ONLY the current turn's tool_trace."""
    by_pid: dict[str, ParameterEvidence] = {}
    summary_counts: set[Decimal] = set()
    all_dates: set[datetime.date] = set()
    all_limitations: list[str] = []

    for entry in tool_trace:
        tname = entry.get("tool_name")
        out = entry.get("output")
        if not isinstance(out, dict):
            continue

        for lim in out.get("limitations", []):
            if isinstance(lim, str) and lim not in all_limitations:
                all_limitations.append(lim)

        if tname == "search_parameters":
            summary_counts.add(Decimal(int(out.get("candidate_count", 0))))
            for c in out.get("candidates", []):
                if not isinstance(c, dict) or not c.get("parameter_id"):
                    continue
                ev = _ensure_param(by_pid, c["parameter_id"], c.get("canonical_name"))
                for alias in c.get("aliases", []):
                    if isinstance(alias, str) and normalize_test_name(alias):
                        ev.names.add(normalize_test_name(alias))
                for u in [c.get("canonical_unit"), *c.get("supported_units", [])]:
                    if isinstance(u, str) and normalize_unit_key(u):
                        ev.allowed_units.add(normalize_unit_key(u))

        elif tname == "get_parameter_history":
            pid = out.get("parameter_id")
            if pid:
                ev = _ensure_param(by_pid, pid, out.get("parameter_name"))
                obs_list = out.get("observations", [])
                summary_counts.add(Decimal(len(obs_list)))
                ev.counts.append(Decimal(len(obs_list)))
                for obs in obs_list:
                    if isinstance(obs, dict):
                        _add_observation_fact(ev, obs)
                        if (d := _parse_iso_date(obs.get("report_date"))) is not None:
                            all_dates.add(d)

        elif tname == "get_latest_observations":
            for item in out.get("items", []):
                if not isinstance(item, dict) or not item.get("parameter_id"):
                    continue
                ev = _ensure_param(by_pid, item["parameter_id"], item.get("parameter_name"))
                obs = item.get("observation")
                if isinstance(obs, dict):
                    _add_observation_fact(ev, obs)
                    if (d := _parse_iso_date(obs.get("report_date"))) is not None:
                        all_dates.add(d)

        elif tname == "compare_parameter_observations":
            pid = out.get("parameter_id")
            if pid:
                ev = _ensure_param(by_pid, pid, out.get("parameter_name"))
                for key in ("previous_observation", "current_observation"):
                    obs = out.get(key)
                    if isinstance(obs, dict):
                        _add_observation_fact(ev, obs)
                        if (d := _parse_iso_date(obs.get("report_date"))) is not None:
                            all_dates.add(d)
                comp = out.get("comparison")
                if isinstance(comp, dict) and comp.get("comparable"):
                    if (ac := _to_decimal(comp.get("absolute_change"))) is not None:
                        ev.abs_changes.append(ac)
                    if (pc := _to_decimal(comp.get("percent_change"))) is not None:
                        ev.pct_changes.append(pc)
                    direction = comp.get("direction")
                    if isinstance(direction, str) and direction:
                        ev.allowed_directions.add(direction)
                    for st_k in ("previous_status", "current_status"):
                        st_v = comp.get(st_k)
                        if isinstance(st_v, str):
                            try:
                                ev.allowed_statuses.add(ResultStatus(st_v))
                            except ValueError:
                                pass

        elif tname == "get_user_snapshot":
            items = out.get("items", [])
            summary_counts.add(Decimal(len(items)))
            for item in items:
                if not isinstance(item, dict) or not item.get("parameter_id"):
                    continue
                ev = _ensure_param(by_pid, item["parameter_id"], item.get("canonical_name"))
                if item.get("history_available"):
                    _add_observation_fact(ev, item)
                    if (d := _parse_iso_date(item.get("latest_report_date"))) is not None:
                        all_dates.add(d)
                if item.get("previous_exists"):
                    prev_fact = ObservationFact()
                    for pk in ("previous_value", "previous_value_canonical"):
                        if (pv := _to_decimal(item.get(pk))) is not None:
                            prev_fact.values.append(pv)
                    prev_fact.units = set(ev.allowed_units)
                    ev.observations.append(prev_fact)
                if item.get("comparable") and (ad := _to_decimal(item.get("absolute_difference"))) is not None:
                    ev.abs_changes.append(ad)
                    if ad > 0:
                        ev.allowed_directions.add("increased")
                    elif ad < 0:
                        ev.allowed_directions.add("decreased")
                    else:
                        ev.allowed_directions.add("unchanged")

        elif tname == "get_parameter_profile":
            pid = out.get("parameter_id")
            if pid:
                ev = _ensure_param(by_pid, pid, out.get("parameter_name"))
                if out.get("profile_available"):
                    ev.history_available = True
                    for ck in ("times_seen", "times_abnormal", "streak_length"):
                        if (cd := _to_decimal(out.get(ck))) is not None:
                            ev.counts.append(cd)
                    if (bv := _to_decimal(out.get("baseline_value_canonical"))) is not None:
                        ev.observations.append(ObservationFact(values=[bv]))
                    for dk in ("first_abnormal_date", "last_abnormal_date"):
                        if (dd := _parse_iso_date(out.get(dk))) is not None:
                            ev.allowed_dates.add(dd)
                            all_dates.add(dd)
                    if isinstance(out.get("current_status"), str):
                        try:
                            ev.allowed_statuses.add(ResultStatus(out["current_status"]))
                        except ValueError:
                            pass

        elif tname == "get_parameter_transitions":
            pid = out.get("parameter_id")
            if pid:
                ev = _ensure_param(by_pid, pid, out.get("parameter_name"))
                trs = out.get("transitions", [])
                summary_counts.add(Decimal(len(trs)))
                ev.counts.append(Decimal(len(trs)))
                for tr in trs:
                    if not isinstance(tr, dict):
                        continue
                    ev.history_available = True
                    f1 = ObservationFact()
                    f2 = ObservationFact()
                    if (pv := _to_decimal(tr.get("previous_value_canonical"))) is not None:
                        f1.values.append(pv)
                    if (cv := _to_decimal(tr.get("current_value_canonical"))) is not None:
                        f2.values.append(cv)
                    ev.observations.extend([f1, f2])
                    if (ac := _to_decimal(tr.get("absolute_change"))) is not None:
                        ev.abs_changes.append(ac)
                        if ac > 0:
                            ev.allowed_directions.add("increased")
                        elif ac < 0:
                            ev.allowed_directions.add("decreased")
                        else:
                            ev.allowed_directions.add("unchanged")
                    if (pc := _to_decimal(tr.get("percent_change"))) is not None:
                        ev.pct_changes.append(pc)
                    for stk in ("previous_status", "current_status"):
                        if isinstance(tr.get(stk), str):
                            try:
                                ev.allowed_statuses.add(ResultStatus(tr[stk]))
                            except ValueError:
                                pass

        elif tname == "get_latest_abnormal_parameters":
            items = out.get("items", [])
            summary_counts.add(Decimal(int(out.get("abnormal_count", len(items)))))
            for item in items:
                if not isinstance(item, dict) or not item.get("parameter_id"):
                    continue
                ev = _ensure_param(by_pid, item["parameter_id"], item.get("canonical_name"))
                _add_observation_fact(ev, item)
                if (d := _parse_iso_date(item.get("report_date"))) is not None:
                    all_dates.add(d)
                prev = item.get("previous_observation")
                if isinstance(prev, dict):
                    _add_observation_fact(ev, prev)
                    if (d := _parse_iso_date(prev.get("report_date"))) is not None:
                        all_dates.add(d)

    return by_pid, summary_counts, all_dates, all_limitations


def _build_registry_name_index(
    registry_entries: list[CatalogEntry] | None,
) -> dict[str, str]:
    """Map normalized parameter names/aliases -> parameter_id for all registry entries."""
    name_to_pid: dict[str, str] = {}
    for entry in registry_entries or []:
        for candidate in (entry.parameter_id, entry.canonical_name, *entry.aliases):
            norm = normalize_test_name(candidate)
            if len(norm) >= 2:
                name_to_pid.setdefault(norm, entry.parameter_id)
    return name_to_pid


def _match_parameters_in_text(
    text: str,
    by_pid: dict[str, ParameterEvidence],
    registry_name_map: dict[str, str],
) -> tuple[list[str], list[str]]:
    """Return (matched_retrieved_pids, matched_unretrieved_registry_pids) in `text`."""
    norm_text = f" {normalize_test_name(text)} "
    retrieved_hits: list[tuple[int, str, str]] = []
    for pid, ev in by_pid.items():
        for nm in ev.names:
            if len(nm) >= 2 and f" {nm} " in norm_text:
                retrieved_hits.append((len(nm), pid, nm))

    retrieved_pids: list[str] = []
    remaining_text = norm_text
    for _, pid, nm in sorted(retrieved_hits, reverse=True):
        if f" {nm} " in remaining_text:
            if pid not in retrieved_pids:
                retrieved_pids.append(pid)
            remaining_text = remaining_text.replace(f" {nm} ", " ")

    unretrieved_hits: list[tuple[int, str, str]] = []
    for nm, pid in registry_name_map.items():
        if pid in by_pid:
            continue
        if f" {nm} " in remaining_text:
            unretrieved_hits.append((len(nm), pid, nm))

    unretrieved_pids: list[str] = []
    for _, pid, nm in sorted(unretrieved_hits, reverse=True):
        if f" {nm} " in remaining_text:
            if pid not in unretrieved_pids:
                unretrieved_pids.append(pid)
            remaining_text = remaining_text.replace(f" {nm} ", " ")

    return retrieved_pids, unretrieved_pids


def _split_into_segments(response_text: str) -> list[str]:
    """Split text into lines and sentence clauses without splitting decimal numbers."""
    segments: list[str] = []
    for line in response_text.splitlines():
        clean = line.strip()
        if not clean:
            continue
        # Do not split markdown table rows internally by sentence punctuation.
        if clean.startswith("|"):
            segments.append(clean)
            continue
        parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9*#-])", clean)
        for p in parts:
            if p.strip():
                segments.append(p.strip())
    return segments


def _split_multi_param_segment(
    segment: str,
    by_pid: dict[str, ParameterEvidence],
    registry_name_map: dict[str, str],
) -> list[str]:
    """Sub-split a multi-parameter prose sentence on ';', ', and ', or ' and ' when needed."""
    ret, unret = _match_parameters_in_text(segment, by_pid, registry_name_map)
    if len(ret) + len(unret) <= 1 or segment.startswith("|"):
        return [segment]
    subparts = re.split(r"\s*;\s*|\s*,\s+and\s+|\s+\band\b\s+", segment)
    return [s.strip() for s in subparts if s.strip()]


def _ranges_match(claimed: ParsedRange, allowed: ParsedRange) -> bool:
    if claimed.range_type != allowed.range_type:
        return False
    if claimed.low is not None and allowed.low is not None:
        if abs(Decimal(str(claimed.low)) - Decimal(str(allowed.low))) > EXACT_TOLERANCE:
            return False
    elif claimed.low != allowed.low:
        return False
    if claimed.high is not None and allowed.high is not None:
        if abs(Decimal(str(claimed.high)) - Decimal(str(allowed.high))) > EXACT_TOLERANCE:
            return False
    elif claimed.high != allowed.high:
        return False
    return True


def _validate_segment_against_param(
    segment: str,
    ev: ParameterEvidence,
    summary_counts: set[Decimal],
) -> list[str]:
    """Validate all factual claims in `segment` strictly against `ev`."""
    warnings: list[str] = []
    is_missing_notice = bool(MISSING_HISTORY_CUE_PATTERN.search(segment))

    # 1. Dates
    masked = segment
    segment_dates: set[datetime.date] = set()
    for d_match in DATE_PATTERN.finditer(segment):
        raw_d = d_match.group(0)
        parsed_d = parse_date_text(raw_d, day_first=True)
        if parsed_d is None or parsed_d not in ev.allowed_dates:
            warnings.append(
                f"Date '{raw_d}' for {ev.canonical_name} does not match retrieved observations."
            )
        else:
            segment_dates.add(parsed_d)
        masked = masked.replace(raw_d, " ")

    scoped_obs = (
        [o for o in ev.observations if o.report_date in segment_dates]
        if segment_dates
        and any(o.report_date in segment_dates for o in ev.observations)
        else ev.observations
    )
    scoped_statuses = (
        {o.status for o in scoped_obs if o.status is not None}
        if segment_dates
        and any(o.report_date in segment_dates and o.status is not None for o in ev.observations)
        else ev.allowed_statuses
    )

    # 2. Reference ranges (skip "from X to Y" value-transition phrasing)
    for pat in (TWO_SIDED_RANGE_PATTERN, ONE_SIDED_RANGE_PATTERN):
        for r_match in pat.finditer(masked):
            prefix = masked[max(0, r_match.start() - 12) : r_match.start()]
            if re.search(r"\bfrom\s+$", prefix, re.IGNORECASE):
                continue
            raw_r = r_match.group("range")
            parsed_r = parse_reference_range(raw_r)
            if parsed_r.range_type not in {RangeType.MISSING, RangeType.UNPARSEABLE}:
                if not any(_ranges_match(parsed_r, ar) for ar in ev.allowed_ranges):
                    warnings.append(
                        f"Reference range '{raw_r}' for {ev.canonical_name} does not match retrieved range."
                    )
            masked = masked.replace(r_match.group(0), " ")

    # 3. Status claims
    if not is_missing_notice:
        for pat, st in STATUS_PATTERNS:
            if st is not None and pat.search(segment):
                if st not in scoped_statuses:
                    warnings.append(
                        f"Status '{st.value}' for {ev.canonical_name} is not supported by retrieved observations."
                    )

    # 4. Trend direction claims
    if not is_missing_notice:
        for pat, tdir in TREND_PATTERNS:
            if pat.search(segment):
                expected = DIRECTION_MAP.get(tdir)
                if expected and expected not in ev.allowed_directions:
                    warnings.append(
                        f"Trend direction '{expected}' for {ev.canonical_name} is not supported by comparable tool results."
                    )

    # 5. Value + Unit pairs & standalone percentages
    # Strip markdown list prefixes like "1. "
    masked = re.sub(r"^\s*\d+\.\s+", " ", masked)
    spans_to_mask: list[str] = []
    for m in VALUE_UNIT_PATTERN.finditer(masked):
        num_str = m.group("num")
        pct = m.group("pct")
        unit_raw = m.group("unit")
        dec = _to_decimal(num_str)
        if dec is None:
            continue

        trailing = masked[m.end() : m.end() + 40]
        if COUNT_CONTEXT_PATTERN.search(trailing):
            if any(abs(dec - c) <= EXACT_TOLERANCE for c in ev.counts) or any(
                abs(dec - c) <= EXACT_TOLERANCE for c in summary_counts
            ):
                spans_to_mask.append(m.group(0))
                continue

        if pct:
            # Allow percentage if it matches percent_change OR if parameter's unit is '%' and value matches an observation with '%'.
            matches_pct = any(abs(dec - p) <= PERCENT_TOLERANCE for p in ev.pct_changes)
            matches_pct_obs = any(
                "%" in obs.units
                and any(abs(dec - v) <= EXACT_TOLERANCE for v in obs.values)
                for obs in ev.observations
            )
            if not matches_pct and not matches_pct_obs:
                warnings.append(
                    f"Percentage '{num_str}%' for {ev.canonical_name} is not supported by deterministic calculations."
                )
            else:
                spans_to_mask.append(m.group(0))
            continue

        norm_u = normalize_unit_key(unit_raw) if unit_raw else ""
        # Check same-observation (and date-scoped) pairing!
        matched_obs = False
        for obs in scoped_obs:
            val_ok = any(abs(dec - v) <= EXACT_TOLERANCE for v in obs.values)
            if not val_ok:
                continue
            if norm_u:
                if norm_u in obs.units:
                    matched_obs = True
                    break
            else:
                matched_obs = True
                break

        if not matched_obs and not norm_u:
            # Also permit absolute_change when unitless or matching parameter units.
            if any(abs(dec - ac) <= EXACT_TOLERANCE for ac in ev.abs_changes):
                matched_obs = True
        elif not matched_obs and norm_u:
            if norm_u in ev.allowed_units and any(
                abs(dec - ac) <= EXACT_TOLERANCE for ac in ev.abs_changes
            ):
                matched_obs = True

        if not matched_obs:
            desc = f"{num_str} {unit_raw}".strip() if unit_raw else num_str
            warnings.append(
                f"Value '{desc}' for {ev.canonical_name} does not match any retrieved observation."
            )
        else:
            spans_to_mask.append(m.group(0))

    # 6. Standalone units mentioned in segment (excluding already-validated value+unit/pct spans)
    unit_scan_text = masked
    for sp in spans_to_mask:
        unit_scan_text = unit_scan_text.replace(sp, " ")
    for u_match in UNIT_PATTERN.finditer(unit_scan_text):
        raw_u = u_match.group(0)
        norm_u = normalize_unit_key(raw_u)
        if norm_u and norm_u not in ev.allowed_units:
            warnings.append(
                f"Unit '{raw_u}' for {ev.canonical_name} is not supported by retrieved observations."
            )

    return warnings


def _segment_has_factual_claim(segment: str) -> bool:
    if DATE_PATTERN.search(segment):
        return True
    if VALUE_UNIT_PATTERN.search(re.sub(r"^\s*\d+\.\s+", " ", segment)):
        return True
    if any(st is not None and pat.search(segment) for pat, st in STATUS_PATTERNS):
        return True
    if any(pat.search(segment) for pat, _ in TREND_PATTERNS):
        return True
    return False


def is_retrieval_required(
    user_message: str, registry_entries: list[CatalogEntry] | None = None
) -> bool:
    """Return True if user_message asks about personal lab records/parameters."""
    if not user_message.strip():
        return False
    if HISTORICAL_QUERY_CUE_PATTERN.search(user_message):
        return True
    norm_msg = f" {normalize_test_name(user_message)} "
    for entry in registry_entries or []:
        for cand in (entry.parameter_id, entry.canonical_name, *entry.aliases):
            nc = normalize_test_name(cand)
            if len(nc) >= 2 and f" {nc} " in norm_msg:
                return True
    return False


def _build_deterministic_fallback(
    tool_trace: list[dict[str, Any]],
    by_pid: dict[str, ParameterEvidence],
    all_limitations: list[str],
    focus_pids: set[str] | None = None,
) -> str:
    """Construct a safe, strictly verified summary from tool outputs with zero unverified claims."""
    if not tool_trace or not by_pid:
        return (
            "I could not verify those laboratory details against your retrieved records. "
            "Please ask about a specific test in your uploaded reports."
        )

    target_evs = [
        ev for pid, ev in by_pid.items() if not focus_pids or pid in focus_pids
    ]
    if not target_evs:
        target_evs = list(by_pid.values())

    lines: list[str] = ["Verified laboratory summary from your records:"]
    for ev in target_evs:
        if not ev.observations:
            lines.append(
                f"- {ev.canonical_name} ({ev.parameter_id}): No verified historical observations available."
            )
            continue
        dated = [o for o in ev.observations if o.report_date is not None]
        latest = (
            max(dated, key=lambda o: o.report_date)  # type: ignore[arg-type]
            if dated
            else ev.observations[-1]
        )
        val_str = str(latest.values[0]) if latest.values else "N/A"
        unit_str = latest.display_unit or next(iter(latest.units), "")
        date_str = latest.report_date.isoformat() if latest.report_date else "unknown date"
        status_str = latest.status.value if latest.status else "UNKNOWN"
        lines.append(
            f"- {ev.canonical_name} ({ev.parameter_id}): {val_str} {unit_str} on {date_str} ({status_str}).".replace("  ", " ")
        )
    if all_limitations:
        lines.append(f"Limitations: {'; '.join(all_limitations)}")
    return "\n".join(lines)


def validate_chat_response(
    response_text: str,
    tool_trace: list[dict[str, Any]],
    *,
    user_message: str = "",
    registry_entries: list[CatalogEntry] | None = None,
) -> ChatGroundingResult:
    """Validate assistant reply per-parameter and per-observation against tool_trace."""
    warnings: list[str] = []

    # 1. Medical safety boundaries (always enforced, even with empty trace).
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

    # 2. Empty tool trace check: greetings/general questions allowed; historical queries blocked.
    if not tool_trace:
        if user_message and is_retrieval_required(user_message, registry_entries):
            warnings.append(
                "Historical laboratory query was answered without deterministic tool retrieval."
            )
            return ChatGroundingResult(
                status="WARNING",
                warnings=warnings,
                safe_response=(
                    "I could not retrieve verified laboratory records to answer that question. "
                    "Please try asking again with a specific test name or check your uploaded reports."
                ),
            )
        if _segment_has_factual_claim(response_text):
            warnings.append(
                "Response made laboratory factual claims without any tool retrieval."
            )
            return ChatGroundingResult(
                status="WARNING",
                warnings=warnings,
                safe_response=(
                    "I can only state laboratory measurements, dates, or statuses after retrieving "
                    "your verified records. Please ask about a specific test from your reports."
                ),
            )
        return ChatGroundingResult(
            status="VALID", warnings=[], safe_response=response_text
        )

    by_pid, summary_counts, all_dates, all_limitations = _build_evidence_index(
        tool_trace
    )
    registry_name_map = _build_registry_name_index(registry_entries)

    active_pid: str | None = None
    verified_segments: list[str] = []
    any_segment_failed = False

    for raw_seg in _split_into_segments(response_text):
        for seg in _split_multi_param_segment(raw_seg, by_pid, registry_name_map):
            ret_pids, unret_pids = _match_parameters_in_text(
                seg, by_pid, registry_name_map
            )

            # Check for unretrieved registry parameter names making factual claims.
            if unret_pids and _segment_has_factual_claim(seg):
                for upid in unret_pids:
                    warnings.append(
                        f"Unsupported parameter '{upid}': no evidence retrieved in this turn."
                    )
                any_segment_failed = True
                continue

            if len(ret_pids) == 1:
                target_pid = ret_pids[0]
                active_pid = target_pid
            elif len(ret_pids) > 1:
                # Ambiguous multi-parameter clause that couldn't be separated cleanly.
                if _segment_has_factual_claim(seg) and not MISSING_HISTORY_CUE_PATTERN.search(seg):
                    warnings.append(
                        "Factual claim could not be cleanly isolated to a single parameter."
                    )
                    any_segment_failed = True
                else:
                    verified_segments.append(seg)
                active_pid = None
                continue
            else:
                # No parameter named in this segment.
                if not _segment_has_factual_claim(seg):
                    verified_segments.append(seg)
                    continue
                if active_pid is not None and ANAPHORIC_CUE_PATTERN.search(seg):
                    target_pid = active_pid
                elif len(by_pid) == 1:
                    target_pid = next(iter(by_pid))
                    active_pid = target_pid
                else:
                    # Check if this is purely a summary count line (e.g., "You have 2 abnormal parameters.").
                    nums = [
                        _to_decimal(m.group("num"))
                        for m in VALUE_UNIT_PATTERN.finditer(seg)
                    ]
                    if (
                        nums
                        and all(d is not None and d in summary_counts for d in nums)
                        and not DATE_PATTERN.search(seg)
                    ):
                        verified_segments.append(seg)
                        continue
                    warnings.append(
                        "Factual claim could not be associated with a retrieved parameter."
                    )
                    any_segment_failed = True
                    continue

            seg_warnings = _validate_segment_against_param(
                seg, by_pid[target_pid], summary_counts
            )
            if seg_warnings:
                warnings.extend(seg_warnings)
                any_segment_failed = True
            else:
                verified_segments.append(seg)

    if warnings:
        # Fail safely: never retain unsupported claims in safe_response.
        mentioned_ret, _ = _match_parameters_in_text(
            response_text, by_pid, registry_name_map
        )
        safe_text = _build_deterministic_fallback(
            tool_trace,
            by_pid,
            all_limitations,
            focus_pids=set(mentioned_ret) if mentioned_ret else None,
        )
        return ChatGroundingResult(
            status="WARNING",
            warnings=warnings,
            safe_response=safe_text,
        )

    return ChatGroundingResult(
        status="VALID", warnings=[], safe_response=response_text
    )

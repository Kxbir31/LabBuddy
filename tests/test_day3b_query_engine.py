"""Comprehensive Day 3B tests for the deterministic longitudinal query engine."""

import datetime
from pathlib import Path

import pytest

from database.models import DateSource
from database.repository import ReportRepository
from memory.memory_service import rebuild_user_memory
from memory.query_service import LongitudinalQueryService
from services.result_schemas import (
    REASON_MISSING_RANGE,
    REASON_UNIT_NOT_RECOGNIZED,
    REASON_UNMAPPED_TEST_NAME,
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


def _ing(file_hash: str, lab: str = "City Lab") -> IngestedReport:
    return IngestedReport(
        file_name=f"{file_hash}.pdf",
        file_hash=file_hash,
        page_texts=["Report"],
        raw_rows=[],
        metadata=ReportMetadata(
            report_date=LabeledDate(
                value=datetime.date(2026, 1, 1), label="Date", is_ambiguous=False
            ),
            lab_name=lab,
            page_count=1,
        ),
    )


def _res(
    parameter_id: str | None = "CBC_HEMOGLOBIN",
    *,
    original_name: str = "Hemoglobin",
    value: float | None = 14.0,
    unit: str = "g/dL",
    unit_normalized: str | None = "g/dL",
    value_canonical: float | None = 14.0,
    ref_low: float | None = 13.0,
    ref_high: float | None = 17.0,
    ref_text: str = "13.0 - 17.0",
    ref_type: RangeType = RangeType.TWO_SIDED,
    status: ResultStatus = ResultStatus.NORMAL,
    parse_status: ParseStatus = ParseStatus.VERIFIED,
    reasons: list[str] | None = None,
    position: int = 1,
) -> ParsedResult:
    return ParsedResult(
        original_name=original_name,
        test_id=parameter_id,
        canonical_name="Hemoglobin" if parameter_id == "CBC_HEMOGLOBIN" else None,
        value=value,
        value_text=str(value) if value is not None else "",
        unit=unit,
        unit_normalized=unit_normalized,
        value_canonical=value_canonical,
        reference=ParsedRange(
            low=ref_low,
            high=ref_high,
            range_type=ref_type,
            original_text=ref_text,
        ),
        ref_low_canonical=ref_low if unit_normalized else None,
        ref_high_canonical=ref_high if unit_normalized else None,
        status=status,
        parse_status=parse_status,
        review_reasons=reasons or [],
        source=SourceInfo(
            page_number=1,
            position=position,
            method=ExtractionMethod.TABLE,
            raw_text=f"{original_name} {value}",
        ),
    )


def test_retrieval_empty_single_multi_dates_inactive_and_unknown(tmp_path: Path) -> None:
    """Test empty, single, chronological, same-date tie-break, date range, inactive, and unknown."""
    repo = ReportRepository(tmp_path / "q1.db")
    repo.create_user("u1", "u1@example.com", "U1", "hash")
    svc = LongitudinalQueryService(repo)

    # Unknown parameter_id returns explicit limitation.
    unk = svc.get_parameter_history("u1", "NON_EXISTENT")
    assert unk.history_available is False
    assert "Unknown parameter_id" in unk.limitations[0]

    # Empty history returns cleanly.
    empty = svc.get_parameter_history("u1", "CBC_HEMOGLOBIN")
    assert empty.history_available is False
    assert empty.observations == []

    # Multiple reports including same date (tie-break by report_id ASC) + out-of-order dates.
    r_feb = repo.save_report(
        "u1",
        _ing("h_feb"),
        ParseOutcome(results=[_res(value=15.0, value_canonical=15.0)], unparsed_rows=[]),
        datetime.date(2026, 2, 1),
        DateSource.PARSED,
    )
    r_jan1 = repo.save_report(
        "u1",
        _ing("h_jan1"),
        ParseOutcome(results=[_res(value=12.0, value_canonical=12.0, status=ResultStatus.LOW)], unparsed_rows=[]),
        datetime.date(2026, 1, 1),
        DateSource.PARSED,
    )
    r_jan2 = repo.save_report(
        "u1",
        _ing("h_jan2"),
        ParseOutcome(results=[_res(value=13.5, value_canonical=13.5)], unparsed_rows=[]),
        datetime.date(2026, 1, 1),
        DateSource.PARSED,
    )

    hist = svc.get_parameter_history("u1", "CBC_HEMOGLOBIN")
    assert hist.history_available is True
    assert [(o.report_id, o.value_canonical) for o in hist.observations] == [
        (r_jan1, 12.0),
        (r_jan2, 13.5),
        (r_feb, 15.0),
    ]

    # Date range filtering & limit.
    jan_only = svc.get_parameter_history(
        "u1",
        "CBC_HEMOGLOBIN",
        start_date=datetime.date(2026, 1, 1),
        end_date=datetime.date(2026, 1, 31),
    )
    assert [o.report_id for o in jan_only.observations] == [r_jan1, r_jan2]
    limited = svc.get_parameter_history("u1", "CBC_HEMOGLOBIN", limit=2)
    assert [o.report_id for o in limited.observations] == [r_jan2, r_feb]

    # Deactivated historical parameter remains retrievable.
    assert repo.deactivate_parameter("CBC_HEMOGLOBIN") is True
    hist_inactive = svc.get_parameter_history("u1", "CBC_HEMOGLOBIN")
    assert hist_inactive.history_available is True
    assert hist_inactive.is_active is False
    assert len(hist_inactive.observations) == 3
    assert any("inactive" in lim.lower() for lim in hist_inactive.limitations)

    # Latest observations as_of_date + multi-parameter with missing parameter.
    latest = svc.get_latest_observations(
        "u1", ["CBC_HEMOGLOBIN", "TSH"], as_of_date=datetime.date(2026, 1, 15)
    )
    assert latest.items[0].history_available is True
    assert latest.items[0].observation.report_id == r_jan2
    assert latest.items[1].history_available is False
    assert latest.items[1].observation is None


def test_ownership_isolation_excluded_and_unverified_filtering(tmp_path: Path) -> None:
    """Cross-user data, excluded reports, and NEEDS_REVIEW rows never contaminate verified queries."""
    repo = ReportRepository(tmp_path / "iso.db")
    repo.create_user("u1", "u1@example.com", "U1", "hash")
    repo.create_user("u2", "u2@example.com", "U2", "hash")
    svc = LongitudinalQueryService(repo)

    r1 = repo.save_report(
        "u1",
        _ing("u1_r1"),
        ParseOutcome(results=[_res(value=14.0, value_canonical=14.0)], unparsed_rows=[]),
        datetime.date(2026, 1, 1),
        DateSource.PARSED,
    )
    r2 = repo.save_report(
        "u1",
        _ing("u1_r2"),
        ParseOutcome(
            results=[
                _res(
                    value=10.0,
                    value_canonical=10.0,
                    status=ResultStatus.LOW,
                    parse_status=ParseStatus.NEEDS_REVIEW,
                    reasons=[REASON_MISSING_RANGE],
                )
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 2, 1),
        DateSource.PARSED,
    )
    r_u2 = repo.save_report(
        "u2",
        _ing("u2_r1"),
        ParseOutcome(results=[_res(value=16.0, value_canonical=16.0)], unparsed_rows=[]),
        datetime.date(2026, 3, 1),
        DateSource.PARSED,
    )
    rebuild_user_memory(repo, "u1")
    rebuild_user_memory(repo, "u2")

    # User 2 cannot access User 1's history or compare User 1's reports.
    assert svc.get_parameter_history("u2", "CBC_HEMOGLOBIN").observations[0].report_id == r_u2
    cross_cmp = svc.compare_parameter_observations("u2", "CBC_HEMOGLOBIN", current_report_id=r_u2, previous_report_id=r1)
    assert cross_cmp.comparison_available is False

    # NEEDS_REVIEW r2 is excluded from verified history & snapshot, kept separate if verified_only=False.
    snap = svc.get_user_snapshot("u1")
    assert len(snap.items) == 1
    assert snap.items[0].latest_value == 14.0

    with_unverified = svc.get_parameter_history("u1", "CBC_HEMOGLOBIN", verified_only=False)
    assert len(with_unverified.observations) == 1
    assert len(with_unverified.unverified_observations) == 1
    assert with_unverified.unverified_observations[0].report_id == r2

    # Excluding r1 hides it from history, snapshot, and transitions.
    r3 = repo.save_report(
        "u1",
        _ing("u1_r3"),
        ParseOutcome(results=[_res(value=15.0, value_canonical=15.0)], unparsed_rows=[]),
        datetime.date(2026, 3, 1),
        DateSource.PARSED,
    )
    rebuild_user_memory(repo, "u1")
    assert len(svc.get_parameter_transitions("u1", "CBC_HEMOGLOBIN").transitions) == 1

    repo.set_report_excluded(r1, True)
    assert svc.get_parameter_history("u1", "CBC_HEMOGLOBIN").observations[0].report_id == r3
    assert svc.get_parameter_transitions("u1", "CBC_HEMOGLOBIN").transitions == []


def test_calculations_comparability_zero_prev_and_range_differs(tmp_path: Path) -> None:
    """Verify +/- differences, zero previous value, incompatible units, and range_differs."""
    repo = ReportRepository(tmp_path / "calc.db")
    repo.create_user("u1", "u1@example.com", "U1", "hash")
    svc = LongitudinalQueryService(repo)

    # 1. Positive and negative changes + range_differs.
    r1 = repo.save_report(
        "u1",
        _ing("c1", "Lab A"),
        ParseOutcome(
            results=[_res(value=10.0, value_canonical=10.0, ref_low=12.0, ref_high=16.0, ref_text="12-16", status=ResultStatus.LOW)],
            unparsed_rows=[],
        ),
        datetime.date(2026, 1, 1),
        DateSource.PARSED,
    )
    r2 = repo.save_report(
        "u1",
        _ing("c2", "Lab B"),
        ParseOutcome(
            results=[_res(value=15.0, value_canonical=15.0, ref_low=13.0, ref_high=17.0, ref_text="13-17", status=ResultStatus.NORMAL)],
            unparsed_rows=[],
        ),
        datetime.date(2026, 2, 1),
        DateSource.PARSED,
    )
    cmp_up = svc.compare_parameter_observations("u1", "CBC_HEMOGLOBIN", current_report_id=r2, previous_report_id=r1)
    assert cmp_up.comparison_available is True
    assert cmp_up.comparison.absolute_change == pytest.approx(5.0)
    assert cmp_up.comparison.percent_change == pytest.approx(50.0)
    assert cmp_up.comparison.direction == "increased"
    assert cmp_up.comparison.range_differs is True
    assert cmp_up.comparison.status_transition == "returned_to_normal"

    cmp_down = svc.compare_parameter_observations("u1", "CBC_HEMOGLOBIN", current_report_id=r1, previous_report_id=r2)
    assert cmp_down.comparison.absolute_change == pytest.approx(-5.0)
    assert cmp_down.comparison.percent_change == pytest.approx(-33.3333333333, rel=1e-6)
    assert cmp_down.comparison.direction == "decreased"

    # 2. Previous value == 0.0 -> percent_change is None with explicit explanation.
    r_zero = repo.save_report(
        "u1",
        _ing("z1"),
        ParseOutcome(
            results=[_res("CBC_BASOPHILS_ABS", original_name="Basophils", value=0.0, unit="10^3/uL", unit_normalized="10^3/uL", value_canonical=0.0, ref_low=0.0, ref_high=0.2, ref_text="0 - 0.2")],
            unparsed_rows=[],
        ),
        datetime.date(2026, 1, 1),
        DateSource.PARSED,
    )
    r_nonzero = repo.save_report(
        "u1",
        _ing("z2"),
        ParseOutcome(
            results=[_res("CBC_BASOPHILS_ABS", original_name="Basophils", value=0.1, unit="10^3/uL", unit_normalized="10^3/uL", value_canonical=0.1, ref_low=0.0, ref_high=0.2, ref_text="0 - 0.2")],
            unparsed_rows=[],
        ),
        datetime.date(2026, 2, 1),
        DateSource.PARSED,
    )
    cmp_zero = svc.compare_parameter_observations("u1", "CBC_BASOPHILS_ABS", current_report_id=r_nonzero, previous_report_id=r_zero)
    assert cmp_zero.comparison_available is True
    assert cmp_zero.comparison.absolute_change == pytest.approx(0.1)
    assert cmp_zero.comparison.percent_change is None
    assert any("zero" in lim.lower() for lim in cmp_zero.limitations)

    # 3. Incompatible units -> comparable=False, no arithmetic performed.
    r_u1 = repo.save_report(
        "u1",
        _ing("u1"),
        ParseOutcome(
            results=[_res("ALT_SGPT", original_name="ALT", value=30.0, unit="U/L", unit_normalized="U/L", value_canonical=30.0, ref_low=0.0, ref_high=40.0, ref_text="0-40")],
            unparsed_rows=[],
        ),
        datetime.date(2026, 1, 1),
        DateSource.PARSED,
    )
    r_u2 = repo.save_report(
        "u1",
        _ing("u2"),
        ParseOutcome(
            results=[_res("ALT_SGPT", original_name="ALT", value=0.5, unit="ukat/L", unit_normalized="ukat/L", value_canonical=0.5, ref_low=0.0, ref_high=0.67, ref_text="0-0.67")],
            unparsed_rows=[],
        ),
        datetime.date(2026, 2, 1),
        DateSource.PARSED,
    )
    cmp_incomp = svc.compare_parameter_observations("u1", "ALT_SGPT", current_report_id=r_u2, previous_report_id=r_u1)
    assert cmp_incomp.comparison_available is False
    assert cmp_incomp.comparison.comparable is False
    assert "Incompatible normalized units" in cmp_incomp.comparison.incomparable_reason


def test_abnormal_summary_and_day3a_review_integration(tmp_path: Path) -> None:
    """Verify latest abnormal summary and Day 3A human-review integration into Day 3B queries."""
    repo = ReportRepository(tmp_path / "int3b.db")
    repo.create_user("u1", "u1@example.com", "U1", "hash")
    svc = LongitudinalQueryService(repo)

    # Report 1: Hb 14.0 NORMAL, TSH 5.5 HIGH.
    repo.save_report(
        "u1",
        _ing("i1"),
        ParseOutcome(
            results=[
                _res("CBC_HEMOGLOBIN", value=14.0, value_canonical=14.0, status=ResultStatus.NORMAL),
                _res("TSH", original_name="TSH", value=5.5, unit="mIU/L", unit_normalized="mIU/L", value_canonical=5.5, ref_low=0.4, ref_high=4.0, ref_text="0.4-4.0", status=ResultStatus.HIGH, position=2),
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 1, 1),
        DateSource.PARSED,
    )
    # Report 2: TSH returns to NORMAL (2.0); unmapped Hb 11.0 LOW (NEEDS_REVIEW).
    r2 = repo.save_report(
        "u1",
        _ing("i2"),
        ParseOutcome(
            results=[
                _res("TSH", original_name="TSH", value=2.0, unit="mIU/L", unit_normalized="mIU/L", value_canonical=2.0, ref_low=0.4, ref_high=4.0, ref_text="0.4-4.0", status=ResultStatus.NORMAL),
                _res(
                    None,
                    original_name="Hb Custom",
                    value=11.0,
                    unit="g/dL",
                    unit_normalized=None,
                    value_canonical=None,
                    ref_low=13.0,
                    ref_high=17.0,
                    ref_text="13.0-17.0",
                    status=ResultStatus.LOW,
                    parse_status=ParseStatus.NEEDS_REVIEW,
                    reasons=[REASON_UNMAPPED_TEST_NAME],
                    position=2,
                ),
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 2, 1),
        DateSource.PARSED,
    )
    rebuild_user_memory(repo, "u1")

    # Before Day 3A confirmation: TSH is now NORMAL (so 0 abnormal latest!), unmapped Hb is NOT in verified history.
    abn_before = svc.get_latest_abnormal_parameters("u1")
    assert abn_before.abnormal_count == 0
    assert len(svc.get_parameter_history("u1", "CBC_HEMOGLOBIN").observations) == 1

    # Confirm unmapped Hb via Day 3A.
    unmapped_res = [r for r in repo.get_results_for_report(r2) if r.parameter_id is None][0]
    repo.resolve_result_parameter("u1", r2, unmapped_res.id, "CBC_HEMOGLOBIN", "Confirmed Hb")

    # Now Hb 11.0 LOW appears in verified history, snapshot, comparison, profile, transitions, and abnormal summary!
    hist_after = svc.get_parameter_history("u1", "CBC_HEMOGLOBIN")
    assert len(hist_after.observations) == 2

    abn_after = svc.get_latest_abnormal_parameters("u1")
    assert abn_after.abnormal_count == 1
    assert abn_after.items[0].parameter_id == "CBC_HEMOGLOBIN"
    assert abn_after.items[0].status == ResultStatus.LOW
    assert abn_after.items[0].status_changed_from_previous is True
    assert abn_after.items[0].previous_status == ResultStatus.NORMAL

    prof = svc.get_parameter_profile("u1", "CBC_HEMOGLOBIN")
    assert prof.profile_available is True
    assert prof.times_seen == 2
    assert prof.times_abnormal == 1
    assert prof.current_status == ResultStatus.LOW

    trans = svc.get_parameter_transitions("u1", "CBC_HEMOGLOBIN")
    assert trans.transitions_available is True
    assert trans.transitions[0].label == "newly_abnormal"

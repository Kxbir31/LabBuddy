"""Tests for services.test_catalog."""

import json
from pathlib import Path

import pytest

from services.test_catalog import (
    find_catalog_matches,
    load_catalog,
    match_unit,
    normalize_test_name,
    normalize_unit_key,
)


def test_load_catalog_succeeds() -> None:
    """Default catalog JSON loads and validates cleanly."""
    catalog = load_catalog()
    assert len(catalog) >= 35


def test_load_catalog_rejects_duplicate_test_ids(tmp_path: Path) -> None:
    """Duplicate test_id entries raise a clear ValueError."""
    entry = {
        "test_id": "CBC_HEMOGLOBIN",
        "canonical_name": "Hemoglobin",
        "category": "CBC",
        "aliases": ["hb"],
        "canonical_unit": "g/dL",
        "unit_aliases": [{"text": "g/dL", "factor": 1.0}],
        "plausible_min": 1.0,
        "plausible_max": 30.0,
    }
    bad_file = tmp_path / "dup.json"
    bad_file.write_text(json.dumps({"entries": [entry, entry]}), encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate parameter_id"):
        load_catalog(bad_file)


@pytest.mark.parametrize(
    ("printed_name", "expected_id"),
    [
        ("Hb", "CBC_HEMOGLOBIN"),
        ("HGB", "CBC_HEMOGLOBIN"),
        ("Haemoglobin", "CBC_HEMOGLOBIN"),
        ("S.G.P.T. (ALT)", "ALT_SGPT"),
    ],
)
def test_find_catalog_matches_aliases(printed_name: str, expected_id: str) -> None:
    """Common Indian lab aliases map to the expected canonical test_id."""
    catalog = load_catalog()
    assert normalize_test_name("S.G.P.T. (ALT)") == normalize_test_name("SGPT ALT")
    matches = find_catalog_matches(printed_name, "", catalog)
    assert len(matches) == 1
    assert matches[0].test_id == expected_id


def test_find_catalog_matches_disambiguates_neutrophils_by_unit() -> None:
    """Neutrophils disambiguates between percent and absolute using unit_text."""
    catalog = load_catalog()
    pct = find_catalog_matches("Neutrophils", "%", catalog)
    abs_count = find_catalog_matches("Neutrophils", "10^3/uL", catalog)
    assert [m.test_id for m in pct] == ["CBC_NEUTROPHILS_PCT"]
    assert [m.test_id for m in abs_count] == ["CBC_NEUTROPHILS_ABS"]


def test_find_catalog_matches_unknown_returns_empty() -> None:
    """Unknown test names return an empty list without fuzzy guessing."""
    catalog = load_catalog()
    assert find_catalog_matches("Mystery Marker X", "U/L", catalog) == []


def test_match_unit_handles_spelling_variants_and_factors() -> None:
    """Equivalent unit spellings normalize and return exact scale factors."""
    catalog = load_catalog()
    hb = find_catalog_matches("Hb", "", catalog)[0]
    tsh = find_catalog_matches("TSH", "", catalog)[0]
    wbc = find_catalog_matches("WBC", "", catalog)[0]
    plt = find_catalog_matches("Platelets", "", catalog)[0]

    hb_match = match_unit("gm/dL", hb)
    tsh_match = match_unit("µIU/mL", tsh)
    wbc_cumm = match_unit("cells/cumm", wbc)
    plt_lakh = match_unit("lakhs/cumm", plt)

    assert (
        hb_match is not None
        and hb_match.canonical_unit == "g/dL"
        and hb_match.factor == 1.0
    )
    assert (
        tsh_match is not None
        and tsh_match.canonical_unit == "mIU/L"
        and tsh_match.factor == 1.0
    )
    assert (
        wbc_cumm is not None
        and wbc_cumm.canonical_unit == "10^3/uL"
        and wbc_cumm.factor == 0.001
    )
    assert (
        plt_lakh is not None
        and plt_lakh.canonical_unit == "10^3/uL"
        and plt_lakh.factor == 100.0
    )
    assert match_unit("mg/dL", hb) is None


@pytest.mark.parametrize(
    ("raw_unit", "expected_key"),
    [
        ("10\u00b3/\u00b5L", "10^3/ul"),
        ("10*3/uL", "10^3/ul"),
        ("x10^9/L", "10^9/l"),
        ("10^3/uL", "10^3/ul"),
    ],
)
def test_normalize_unit_key_formats(raw_unit: str, expected_key: str) -> None:
    """Superscripts, 10*N, and leading x10 normalize to canonical comparison keys."""
    assert normalize_unit_key(raw_unit) == expected_key

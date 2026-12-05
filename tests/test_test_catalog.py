"""Tests for services.test_catalog."""

import json
from pathlib import Path

import pytest

from services.test_catalog import (
    find_catalog_matches,
    load_catalog,
    match_unit,
    normalize_test_name,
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
        "unit_aliases": ["g/dL"],
        "plausible_min": 1.0,
        "plausible_max": 30.0,
    }
    bad_file = tmp_path / "dup.json"
    bad_file.write_text(json.dumps({"entries": [entry, entry]}), encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate test_id"):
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


def test_match_unit_handles_spelling_variants() -> None:
    """Equivalent unit spellings normalize to the entry's canonical_unit."""
    catalog = load_catalog()
    hb = find_catalog_matches("Hb", "", catalog)[0]
    tsh = find_catalog_matches("TSH", "", catalog)[0]
    assert match_unit("gm/dL", hb) == "g/dL"
    assert match_unit("µIU/mL", tsh) == "mIU/L"
    assert match_unit("mg/dL", hb) is None

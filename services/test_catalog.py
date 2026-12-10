"""Catalog of canonical blood tests, aliases, units, and sanity bounds."""

import json
import re
from pathlib import Path

from pydantic import AliasChoices, BaseModel, Field

DEFAULT_CATALOG_PATH = (
    Path(__file__).resolve().parent.parent / "config" / "test_catalog.json"
)
NON_ALNUM_PATTERN = re.compile(r"[^a-z0-9]+")
SUPERSCRIPT_MAP = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")
SUPERSCRIPT_RUN_PATTERN = re.compile(r"[⁰¹²³⁴⁵⁶⁷⁸⁹]+")
TEN_STAR_PATTERN = re.compile(r"10\*(\d)")


class UnitAlias(BaseModel):
    """A recognized unit spelling paired with its exact scale factor and offset."""

    text: str
    factor: float = 1.0
    offset_value: float = 0.0


class UnitMatch(BaseModel):
    """Result of matching a printed unit to a catalog entry."""

    canonical_unit: str
    factor: float
    offset_value: float = 0.0


class CatalogEntry(BaseModel):
    """Single canonical lab test definition in the catalog."""

    parameter_id: str = Field(
        validation_alias=AliasChoices("parameter_id", "test_id")
    )
    canonical_name: str
    category: str
    aliases: list[str]
    canonical_unit: str
    unit_aliases: list[UnitAlias]
    plausible_min: float
    plausible_max: float

    @property
    def test_id(self) -> str:
        return self.parameter_id


class CatalogFile(BaseModel):
    """Top-level structure of test_catalog.json."""

    entries: list[CatalogEntry]


def load_catalog(path: Path | None = None) -> list[CatalogEntry]:
    """Load and validate the test catalog JSON, rejecting duplicate test_ids."""
    catalog_path = path or DEFAULT_CATALOG_PATH
    raw_data = json.loads(catalog_path.read_text(encoding="utf-8"))
    if isinstance(raw_data, list):
        entries = [CatalogEntry.model_validate(item) for item in raw_data]
    else:
        entries = CatalogFile.model_validate(raw_data).entries

    seen_ids: set[str] = set()
    for entry in entries:
        if entry.parameter_id in seen_ids:
            raise ValueError(f"Duplicate parameter_id in catalog: {entry.parameter_id}")
        seen_ids.add(entry.parameter_id)
    return entries


def normalize_test_name(name: str) -> str:
    """Lowercase a test name and collapse punctuation into single spaces."""
    # Remove periods first so abbreviations like "S.G.P.T." become "sgpt".
    lowered = name.lower().replace(".", "")
    spaced = NON_ALNUM_PATTERN.sub(" ", lowered)
    return " ".join(spaced.split())


def _replace_superscripts(text: str) -> str:
    """Convert runs of superscript digits into caret-prefixed ASCII digits."""
    return SUPERSCRIPT_RUN_PATTERN.sub(
        lambda m: "^" + m.group(0).translate(SUPERSCRIPT_MAP),
        text,
    )


def normalize_unit_key(unit: str) -> str:
    """Normalize a unit string for spelling comparison only."""
    cleaned = unit.strip().lower()
    cleaned = cleaned.replace(" ", "").replace(".", "")
    cleaned = cleaned.replace("µ", "u").replace("μ", "u")
    cleaned = cleaned.replace("×", "x").replace("**", "^")
    cleaned = _replace_superscripts(cleaned)
    cleaned = TEN_STAR_PATTERN.sub(r"10^\1", cleaned)
    if cleaned.startswith("x10"):
        cleaned = cleaned[1:]
    return cleaned


def match_unit(unit_text: str, entry: CatalogEntry) -> UnitMatch | None:
    """Return UnitMatch if unit_text matches any alias, else None."""
    target_key = normalize_unit_key(unit_text)
    if not target_key:
        return None
    for alias in entry.unit_aliases:
        if normalize_unit_key(alias.text) == target_key:
            return UnitMatch(
                canonical_unit=entry.canonical_unit,
                factor=alias.factor,
                offset_value=alias.offset_value,
            )
    return None


TRAILING_FLAG_TOKENS = frozenset({"h", "l", "hh", "ll"})


def find_catalog_matches(
    name: str, unit_text: str, catalog: list[CatalogEntry]
) -> list[CatalogEntry]:
    """Find catalog entries matching name, disambiguating by unit if needed."""
    target_name = normalize_test_name(name)
    if not target_name:
        return []

    def _match_aliases(candidate_name: str) -> list[CatalogEntry]:
        return [
            entry
            for entry in catalog
            if candidate_name in (normalize_test_name(alias) for alias in entry.aliases)
        ]

    name_matches = _match_aliases(target_name)
    if not name_matches:
        tokens = target_name.split()
        if len(tokens) > 1 and tokens[-1] in TRAILING_FLAG_TOKENS:
            name_matches = _match_aliases(" ".join(tokens[:-1]))

    if len(name_matches) <= 1 or not unit_text.strip():
        return name_matches

    unit_filtered = [
        entry for entry in name_matches if match_unit(unit_text, entry) is not None
    ]
    return unit_filtered if unit_filtered else name_matches

"""Footprint fields that name a part number are recognised by their names."""

from collections.abc import Iterator
from types import ModuleType

import pytest

from .wx_harness import load_siblings


@pytest.fixture
def part_fields() -> Iterator[ModuleType]:
    """Load the field-name rules alone; they need neither wx nor pcbnew."""
    with load_siblings("_part_fields_tests", ("part_fields",), {}) as modules:
        yield modules["part_fields"]


@pytest.mark.parametrize(
    "name",
    [
        "MPN",
        "mpn",
        "Manufacturer Part",
        "MANUFACTURER PART",
        "Manufacturer_Part_Number",
        "manufacturer_part_number",
        "Manufacturer Part Number",
        "MFR.Part",
        "mfr.part",
        "MFR_Part_Number",
        "mfr_part_number",
    ],
)
def test_each_mpn_name_is_recognised_in_any_case(
    part_fields: ModuleType, name: str
) -> None:
    """The six MPN names match whatever their capitals."""
    assert part_fields.is_mpn_field(name)
    assert not part_fields.is_part_number_field(name)


@pytest.mark.parametrize(
    "name",
    [
        "Manufacturer",
        "MFR",
        "Manufacturer_Part",
        "Mfr Part",
        "MFR Part",
        "MFR Part Number",
        "MPN ",
        "PART NUMBER",
        "LCSC",
        "LCSC PN",
        "JLCPCB Assigned",
        "Value",
    ],
)
def test_other_names_are_not_mpn_fields(part_fields: ModuleType, name: str) -> None:
    """Only the listed spellings count; punctuation and spaces are not folded."""
    assert not part_fields.is_mpn_field(name)


@pytest.mark.parametrize(
    "name",
    [
        "PART NUMBER",
        "Part Number",
        "part_number",
        "PartNumber",
        "Part No.",
        "Part-No",
        "PN",
        "P/N",
        "p.n.",
    ],
)
def test_part_number_names_match_with_case_and_punctuation_folded(
    part_fields: ModuleType, name: str
) -> None:
    """Spaces, dots, slashes and capitals do not hide a PART NUMBER field."""
    assert part_fields.is_part_number_field(name)
    assert not part_fields.is_mpn_field(name)


@pytest.mark.parametrize(
    "name",
    [
        "Part",
        "Number",
        "Part Num",
        "Part#",
        "PNP",
        "LCSC PN",
        "LCSC Part Number",
        "JLC Part No",
        "Manufacturer Part Number",
    ],
)
def test_other_names_are_not_part_number_fields(
    part_fields: ModuleType, name: str
) -> None:
    """A part number named after a supplier or a manufacturer is not PART NUMBER."""
    assert not part_fields.is_part_number_field(name)


@pytest.mark.parametrize(
    "name",
    [
        "MPN 1",
        "PART NUMBER",
        "p.n.",
        "Part #",
        "Part Num",
        "Mfr. Part #",
        "Mfr Part Number",
        "Manufacturer_Part_No",
        "Mouser Part Number",
        "Digi-Key PN",
    ],
)
def test_a_name_that_mentions_a_part_number_is_recognised(
    part_fields: ModuleType, name: str
) -> None:
    """Whoever's number it is, somebody typed it for a part."""
    assert part_fields.mentions_part_number(name)


@pytest.mark.parametrize(
    "name", ["Value", "Manufacturer", "Part", "Partner", "PNP", "Part Name", "Number"]
)
def test_other_names_mention_no_part_number(part_fields: ModuleType, name: str) -> None:
    """A warning about these would send the user looking for nothing."""
    assert not part_fields.mentions_part_number(name)

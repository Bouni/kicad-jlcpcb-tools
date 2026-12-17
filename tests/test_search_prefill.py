"""The searches a footprint's own fields offer the part selector, in order."""

from collections.abc import Iterator
from types import ModuleType

import pytest

from .wx_harness import load_siblings


@pytest.fixture
def prefill() -> Iterator[ModuleType]:
    """Load the prefill helpers with their real field-name rules, without wx."""
    with load_siblings("_search_prefill_tests", ("search_prefill",), {}) as modules:
        yield modules["search_prefill"]


def _mpn(prefill: ModuleType, text: str) -> object:
    return prefill.FieldPrefill("MPN", text)


def _part_number(prefill: ModuleType, text: str) -> object:
    return prefill.FieldPrefill("PART NUMBER", text)


def test_the_mpn_comes_before_the_part_number_whatever_the_field_order(
    prefill: ModuleType,
) -> None:
    """A user's MPN is tried first even when PART NUMBER is the earlier field."""
    fields = [
        ("Reference", "U1"),
        ("Value", "LM358"),
        ("PART NUMBER", "ACME-0042"),
        ("MPN", "LM358DR"),
    ]

    assert prefill.field_prefills(fields) == (
        _mpn(prefill, "LM358DR"),
        _part_number(prefill, "ACME-0042"),
    )


def test_the_first_filled_field_of_each_kind_is_used_whole(
    prefill: ModuleType,
) -> None:
    """Blank fields are passed over, and nothing is parsed out of a value."""
    fields = [
        ("MPN", "   "),
        ("Manufacturer Part", "BX-XH2.54-4PWZ-R"),
        ("MFR.Part", "XH-4A"),
        ("PN", ""),
        ("Part No.", "MPN: LM358 / C25804"),
        ("PART NUMBER", "ACME-0042"),
    ]

    assert prefill.field_prefills(fields) == (
        _mpn(prefill, "BX-XH2.54-4PWZ-R"),
        _part_number(prefill, "MPN: LM358 / C25804"),
    )


def test_whitespace_closes_up_to_single_spaces(prefill: ModuleType) -> None:
    """Line breaks and tabs in a field become the spaces the search splits on."""
    assert prefill.field_prefills([("MPN", " LM358\tDR\n")]) == (
        _mpn(prefill, "LM358 DR"),
    )


def test_manufacturer_lcsc_and_value_fields_offer_nothing(
    prefill: ModuleType,
) -> None:
    """Only MPN and PART NUMBER fields prefill; an existing LCSC never does."""
    fields = [
        ("Reference", "U1"),
        ("Value", "LM358"),
        ("Footprint", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"),
        ("Manufacturer", "Texas Instruments"),
        ("LCSC", "C7950"),
        ("JLC Part", "C7950"),
    ]

    assert prefill.field_prefills(fields) == ()


@pytest.mark.parametrize(
    ("parts", "expected"),
    [
        pytest.param([], (), id="nothing-selected"),
        pytest.param([("MPN", "PN")], ("MPN", "PN"), id="one-part"),
        pytest.param(
            [("MPN", "PN"), ("MPN", "PN"), ("MPN", "PN")],
            ("MPN", "PN"),
            id="all-agree",
        ),
        pytest.param([("MPN", "PN"), ("MPN2", "PN")], ("PN",), id="mpns-differ"),
        pytest.param([("MPN", "PN"), ("PN",)], ("PN",), id="one-lacks-the-mpn"),
        pytest.param([("MPN",), ("MPN", "PN")], ("MPN",), id="one-lacks-the-pn"),
        pytest.param([("MPN", "PN"), ()], (), id="one-has-neither"),
    ],
)
def test_a_source_applies_only_when_every_part_has_the_same_text(
    prefill: ModuleType, parts: list[tuple[str, ...]], expected: tuple[str, ...]
) -> None:
    """Each source is kept or skipped on its own, in the first part's order."""
    texts = {
        "MPN": _mpn(prefill, "LM358DR"),
        "MPN2": _mpn(prefill, "LM358DT"),
        "PN": _part_number(prefill, "ACME-0042"),
    }

    shared = prefill.shared_prefills([[texts[key] for key in part] for part in parts])

    assert shared == tuple(texts[key] for key in expected)

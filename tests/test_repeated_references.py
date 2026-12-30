"""Which footprints may share a reference, and what the refusal of others says."""

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from .fabrication_test_support import mm
from .wx_harness import load_siblings


@pytest.fixture
def plugin() -> Iterator[SimpleNamespace]:
    """Load the rule, the parts-list facts it compares and the fake backend."""
    with load_siblings(
        "_repeated_references_tests",
        ("board_parts", "repeated_references", "kicad_backend.fake"),
        {},
    ) as modules:
        fake = modules["kicad_backend.fake"]
        rule = modules["repeated_references"]

        def check(*footprints: dict[str, Any]) -> None:
            """Apply the rule to footprints, each its own on the board."""
            rule.require_matching_copies(
                modules["board_parts"].part_facts(
                    fake.component(
                        **{
                            "value": "10k",
                            "footprint": "Lib:R_0603",
                            "fields": {"LCSC": "C100"},
                            "uuid": f"uuid-{index}",
                            "pads": [fake.pad(), fake.pad()],
                            **footprint,
                        }
                    )
                )
                for index, footprint in enumerate(footprints)
            )

        yield SimpleNamespace(check=check, error=rule.ReferencesDiffer, pad=fake.pad)


def _lines(error: Exception) -> list[str]:
    """Return the refusal's text by line."""
    return str(error).splitlines()


def test_the_refusal_lists_every_footprint_and_what_differs(
    plugin: SimpleNamespace,
) -> None:
    """Copies alike in everything share a line, so the odd one stands out."""
    with pytest.raises(plugin.error) as refused:
        plugin.check(
            {"reference": "R1", "position_nm": mm(10, 20)},
            {"reference": "R1", "position_nm": mm(30.123456, 20)},
            {
                "reference": "R1",
                "value": "22k",
                "fields": {},
                "side": "bottom",
                "position_nm": mm(50, 80.9),
            },
            {"reference": "R2"},
        )

    assert _lines(refused.value) == [
        "Footprints share these references but don't match: R1.",
        "",
        "R1 is on 3 footprints, which differ in value and LCSC number:",
        "  - 10k, Lib:R_0603, C100, in the BOM and CPL: "
        "top (10.00, 20.00), top (30.12, 20.00)",
        "  - 22k, Lib:R_0603, no LCSC number or MPN, in the BOM and CPL: "
        "bottom (50.00, 80.90)",
        "",
        "Positions are in mm from the page origin. Give each footprint its own "
        "reference, or make the copies match. Footprints that aren't assembled can "
        "share a reference if all of them are DNP or excluded from both the BOM and "
        "the position files.",
    ]


@pytest.mark.parametrize(
    ("change", "differs", "listed"),
    [
        ({"value": "22k"}, "value", "22k, Lib:R_0603, C100, in the BOM and CPL"),
        ({"value": ""}, "value", "no value, Lib:R_0603, C100, in the BOM and CPL"),
        (
            {"footprint": "Other:R_0603"},
            "footprint",
            "10k, Other:R_0603, C100, in the BOM and CPL",
        ),
        (
            {"fields": {"LCSC": "C200"}},
            "LCSC number",
            "10k, Lib:R_0603, C200, in the BOM and CPL",
        ),
        ({"dnp": True}, "assembly settings", "10k, Lib:R_0603, C100, DNP"),
        (
            {"exclude_from_bom": True},
            "assembly settings",
            "10k, Lib:R_0603, C100, in the CPL only",
        ),
        (
            {"exclude_from_pos": True},
            "assembly settings",
            "10k, Lib:R_0603, C100, in the BOM only",
        ),
        (
            {"exclude_from_bom": True, "exclude_from_pos": True},
            "assembly settings",
            "10k, Lib:R_0603, C100, excluded from both",
        ),
    ],
)
def test_each_difference_is_named_and_shown(
    plugin: SimpleNamespace, change: dict[str, Any], differs: str, listed: str
) -> None:
    """Whatever keeps two copies from matching can be read off their lines."""
    with pytest.raises(plugin.error) as refused:
        plugin.check({"reference": "R1"}, {"reference": "R1", **change})

    lines = _lines(refused.value)
    assert f"R1 is on 2 footprints, which differ in {differs}:" in lines
    assert f"  - {listed}: top (0.00, 0.00)" in lines


@pytest.mark.parametrize(
    ("pads", "fields", "listed"),
    [
        (0, {"MPN": "HS-B"}, "no LCSC number, MPN HS-B"),
        (2, {"MPN": "HS-B"}, "no LCSC number, MPN HS-B"),
        (0, {"MPN": "HS-A", "MFR.Part": "HS-B"}, "no LCSC number, MPN HS-A, HS-B"),
        (2, {"PART NUMBER": "HS-A"}, "no LCSC number or MPN"),
    ],
    ids=["heatsink", "padded", "two-mpns", "no-mpn"],
)
def test_an_mpn_tells_parts_without_an_lcsc_number_apart(
    plugin: SimpleNamespace, pads: int, fields: dict[str, str], listed: str
) -> None:
    """Nothing else says which part to buy, so a BOM line can't stand for both."""
    drawn = {"reference": "HS1", "pads": [plugin.pad() for _ in range(pads)]}
    with pytest.raises(plugin.error) as refused:
        plugin.check({**drawn, "fields": {"MPN": "HS-A"}}, {**drawn, "fields": fields})

    lines = _lines(refused.value)
    assert "HS1 is on 2 footprints, which differ in MPN:" in lines
    assert (
        "  - 10k, Lib:R_0603, no LCSC number, MPN HS-A, in the BOM and CPL: "
        "top (0.00, 0.00)" in lines
    )
    assert f"  - 10k, Lib:R_0603, {listed}, in the BOM and CPL: top (0.00, 0.00)" in (
        lines
    )


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({"MPN": "HS-A"}, {"MPN": "HS-A"}),
        ({"MPN": "HS-A"}, {"Manufacturer Part": " HS-A "}),
        ({"LCSC": "C100", "MPN": "HS-A"}, {"LCSC": "C100", "MPN": "HS-B"}),
        ({"LCSC": "C100", "MPN": "HS-A"}, {"LCSC": "C100"}),
    ],
    ids=["same", "another-field-name", "one-lcsc-number", "one-without-an-mpn"],
)
def test_copies_of_one_part_match_whatever_names_it(
    plugin: SimpleNamespace, first: dict[str, str], second: dict[str, str]
) -> None:
    """Without an LCSC number the MPN names the part; with one it adds nothing."""
    plugin.check(
        *({"reference": "HS1", "pads": (), "fields": each} for each in (first, second))
    )


def test_an_mpn_is_not_called_different_when_only_the_lcsc_number_is(
    plugin: SimpleNamespace,
) -> None:
    """The user has one thing to fix, so the refusal names one."""
    with pytest.raises(plugin.error, match="which differ in LCSC number:"):
        plugin.check(
            {"reference": "HS1", "fields": {"LCSC": "C100", "MPN": "HS-A"}},
            {"reference": "HS1", "fields": {"MPN": "HS-A"}},
        )


@pytest.mark.parametrize(
    ("kinds", "joints"),
    [
        (("smd",), "1 solder joint"),
        (("smd", "pth"), "2 solder joints, through-hole"),
    ],
)
def test_solder_joints_are_shown_once_they_differ(
    plugin: SimpleNamespace, kinds: tuple[str, ...], joints: str
) -> None:
    """One library footprint edited on the board looks the same but for its pads."""
    with pytest.raises(plugin.error) as refused:
        plugin.check(
            {"reference": "J1"},
            {"reference": "J1", "pads": [plugin.pad(kind) for kind in kinds]},
        )

    lines = _lines(refused.value)
    assert "J1 is on 2 footprints, which differ in solder joints:" in lines
    assert (
        "  - 10k, Lib:R_0603, 2 solder joints, C100, in the BOM and CPL: top (0.00, 0.00)"
        in lines
    )
    assert (
        f"  - 10k, Lib:R_0603, {joints}, C100, in the BOM and CPL: top (0.00, 0.00)"
        in lines
    )


def test_every_reference_in_conflict_is_named_first(plugin: SimpleNamespace) -> None:
    """A block of the board pasted without annotating it repeats many references."""
    with pytest.raises(plugin.error) as refused:
        plugin.check(
            *({"reference": name} for name in ("C1", "R1", "R2")),
            {"reference": "R2", "value": "1k"},
            {"reference": "C1", "value": "1u"},
        )

    assert _lines(refused.value)[0] == (
        "Footprints share these references but don't match: C1, R2."
    )


def test_the_short_text_stops_before_a_message_box_outgrows_the_screen(
    plugin: SimpleNamespace,
) -> None:
    """It still names every reference and says what to do; the full text has the rest."""
    names = [f"R{number}" for number in range(1, 41)]
    with pytest.raises(plugin.error) as refused:
        plugin.check(
            *(
                {"reference": name, "position_nm": mm(copy, 0)}
                for name in names
                for copy in range(9)
            ),
            *({"reference": name, "value": "1k"} for name in names),
        )

    full, short = _lines(refused.value), refused.value.short_text().splitlines()
    assert short[0] == full[0]
    assert all(f"{name}," in f"{short[0][:-1]}," for name in names)
    assert short[-1] == full[-1]
    assert len(short) <= 25
    assert short[-3] == "… and 34 more references. The log lists every footprint."
    assert (
        "  - 10k, Lib:R_0603, C100, in the BOM and CPL: top (0.00, 0.00), "
        "top (1.00, 0.00), top (2.00, 0.00), top (3.00, 0.00) and 5 more"
    ) in short
    assert sum("top (8.00, 0.00)" in line for line in full) == len(names)


def test_the_short_text_names_only_so_many_references(plugin: SimpleNamespace) -> None:
    """A second board pasted in repeats every reference; the log names them all."""
    names = [f"R{number}" for number in range(1, 501)]
    with pytest.raises(plugin.error) as refused:
        plugin.check(
            *({"reference": name} for name in names),
            *({"reference": name, "value": "1k"} for name in names),
        )

    first = refused.value.short_text().splitlines()[0]
    assert first == (
        "Footprints share these references but don't match: "
        f"{', '.join(names[:40])} and 460 more."
    )
    assert _lines(refused.value)[0].endswith("R499, R500.")


def test_the_short_text_says_when_one_reference_is_left(
    plugin: SimpleNamespace,
) -> None:
    """Each reference takes three lines, so the seventh is one too many."""
    names = [f"R{number}" for number in range(1, 8)]
    with pytest.raises(plugin.error) as refused:
        plugin.check(
            *({"reference": name} for name in names),
            *({"reference": name, "value": "1k"} for name in names),
        )

    text = refused.value.short_text()
    assert "… and 1 more reference. The log lists every footprint." in text


def test_one_reference_on_many_different_footprints_is_cut_short_too(
    plugin: SimpleNamespace,
) -> None:
    """A board where nothing was annotated can have every part on REF**."""
    with pytest.raises(plugin.error) as refused:
        plugin.check(
            *({"reference": "REF**", "value": f"{ohms}R"} for ohms in range(60))
        )

    short = refused.value.short_text().splitlines()
    assert len(short) <= 25
    assert "REF** is on 60 footprints, which differ in value:" in short
    assert "  … and 52 more. The log lists every footprint." in short


def test_a_short_refusal_is_shown_whole(plugin: SimpleNamespace) -> None:
    """Two footprints fit in a message box, so nothing sends the user to the log."""
    with pytest.raises(plugin.error) as refused:
        plugin.check({"reference": "R1"}, {"reference": "R1", "value": "22k"})

    assert refused.value.short_text() == str(refused.value)


def test_artwork_conflicts_with_nothing(plugin: SimpleNamespace) -> None:
    """Issue #986: a logo nobody excluded shares REF** with excluded ones, and a jack."""
    logo = {"reference": "REF**", "fields": {}, "pads": ()}
    excluded = {"exclude_from_bom": True, "exclude_from_pos": True}

    plugin.check(
        {**logo, "footprint": "Lib:ESD-Logo", **excluded},
        {**logo, "footprint": "Lib:KiCad-Logo", **excluded},
        {**logo, "footprint": "Lib:Custom_Logo_Copper"},
        {"reference": "REF**", "footprint": "Lib:BarrelJack"},
    )


@pytest.mark.parametrize(
    "part",
    [
        {"pads": (), "fields": {"LCSC": "C200"}},
        {"pads": (), "fields": {"LCSC": "C1", "JLC": "C2"}},
        {"pads": (), "fields": {"MPN": "HS-S01"}},
        {"fields": {}},
        {"fields": {}, "pads": "npth"},
    ],
    ids=["numbered", "two-numbers", "mpn", "padded", "mounting-hole"],
)
def test_a_footprint_with_a_pad_or_any_part_number_is_still_checked(
    plugin: SimpleNamespace, part: dict[str, Any]
) -> None:
    """Only a bare drawing is let off; the rest could be parts someone meant to order."""
    if part.get("pads") == "npth":
        part = {**part, "pads": [plugin.pad("npth")]}
    with pytest.raises(plugin.error):
        plugin.check({"reference": "REF**"}, {"reference": "REF**", **part})

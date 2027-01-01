"""The text of the details dialog: how a part is placed, and what is known of it."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
import time
from typing import Any, Optional

import pytest

from jlcfootprint.detail import (
    comparison_facts,
    jlc_facts,
    parse_turn,
    scope,
    summary,
    title,
    your_facts,
)
from jlcfootprint.report import OWN_RULE, Rule

from .jlcfootprint_detail_support import look_closer
from .jlcfootprint_fetch_support import led, sod323, sot23, two_pads
from .jlcfootprint_support import recorded


@pytest.fixture
def details(tmp_path: Path) -> Callable[..., Any]:
    """Return what the check knows of a part whose recorded data has arrived."""
    return lambda *args, **options: look_closer(tmp_path, *args, **options)


def test_the_summary_gives_the_angle_in_the_cpl(details: Callable[..., Any]) -> None:
    """It says what is added to KiCad's angle, and what adds it."""
    part, record = sot23("Q1"), recorded("C2132")
    matched = "Turned 180° to match JLC's footprint."
    detail = details(part, record, kicad_angle=270.0)
    assert title(detail) == "Q1 · C2132"
    assert summary(detail) == [
        matched,
        "In the CPL: 90° (KiCad's 270° + 180°), placed by the middle of your pads.",
    ]
    assert summary(details(part, record, turn=0, kicad_angle=22.5))[-1] == (
        "In the CPL: 22.5° (KiCad's 22.5°), placed by the middle of your pads."
    )
    below = replace(part, is_bottom=True)
    assert summary(details(below, record, kicad_angle=150.0))[-1].startswith(
        "In the CPL: 330° (180° - KiCad's 30° + 180°), "
    )
    assert summary(replace(detail, is_placed=False)) == [
        matched,
        "It is not in the CPL: the board marks it DNP or keeps it out of position files.",
    ]
    exact = details(part, record, exact_origin=True)
    assert summary(exact)[-1].endswith(", placed at JLC's origin.")
    ruled = details(part, rule=Rule(90, (0.0, 0.0), OWN_RULE))
    assert summary(ruled) == [
        "JLC's footprint has not arrived.",
        "Your correction rule for the part number places it: 90°.",
        "In the CPL: 90° (KiCad's 0° + 90°), placed by the middle of your pads.",
    ]
    moved = details(part, rule=Rule(0, (0.5, -1.0), OWN_RULE))
    assert summary(moved)[-1] == (
        "In the CPL: 0° (KiCad's 0°), placed by the middle of your pads, "
        "moved 0.5/-1 mm."
    )
    turned = details(part, turn=0, rule=Rule(0, (0.5, -1.0), OWN_RULE))
    assert summary(turned)[-2:] == [
        "Your correction rule for the part number says 0°, moved 0.5/-1 mm. "
        "It is not applied.",
        "In the CPL: 0° (KiCad's 0°), placed by the middle of your pads.",
    ]
    assert summary(details(part, rules_known=False)) == [
        "JLC's footprint has not arrived.",
        "Your correction rules can't be read.",
    ]


def test_the_summary_has_every_remark_once(details: Callable[..., Any]) -> None:
    """Those of a part with a green sign as well, which its hover text leaves out."""
    remarked = details(led("D1"), recorded("C2286"))
    verdict = replace(remarked.placement.verdict, notes="one end is assumed")

    def lines(**changes: Any) -> list[str]:
        placement = replace(remarked.placement, verdict=replace(verdict, **changes))
        return summary(replace(remarked, placement=placement))

    for changes in (
        {"status": "green", "polarity_light": None},
        {"status": "yellow", "polarity_light": "yellow"},
        {"status": "unknown", "rotation": None},
        {"override_rotation": 90},
        {"status": "failed", "rotation": None},
    ):
        text = "\n".join(lines(**changes)).lower()
        assert text.count("one end is assumed") == 1, changes


def test_the_facts_name_both_footprints(
    details: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The board's, EasyEDA's, and how the two compare."""
    monkeypatch.setattr(time, "localtime", time.gmtime)
    detail = details(sot23("Q1"), recorded("C2132"))
    assert your_facts(detail) == [
        ("Footprint", "Package_TO_SOT_SMD:SOT-23"),
        ("Pads", "3"),
        ("Pitch", "1.90 mm"),
        ("Pins", "1 = B, 2 = E, 3 = C"),
        ("Origin", "the middle of your pads"),
        ("Side", "top"),
        ("Courtyard", "none"),
    ]
    theirs = dict(jlc_facts(detail))
    assert theirs["Footprint"] == "SOT-23-3_L2.9-W1.6-P1.90-LS2.8-BR"
    assert theirs["Pins"] == "1 = B, 2 = E, 3 = C"
    assert theirs["Marked +"] == "nothing"
    assert theirs["Fetched"] == "1970-01-01 00:16"
    compared = dict(comparison_facts(detail))
    assert compared["Turn"] == "180° by the pads' positions"
    assert compared["Confidence"] == "high"
    assert compared["Turn by JLC's name"] == "180°"
    assert compared["Best fit at"] == "0.10 mm right from the middle of your pads"
    assert compared["Overlap"].endswith("at worst")
    bottom = details(
        replace(sot23("Q1", is_bottom=True), courtyard=(-1.0, -2.0, 1.0, 2.5)),
        recorded("C2132"),
    )
    assert dict(your_facts(bottom))["Side"] == "bottom, drawn as seen from there"
    assert dict(your_facts(bottom))["Courtyard"] == "2.00 x 4.50 mm"


def test_where_your_origin_lies(details: Callable[..., Any]) -> None:
    """KiCad's connectors have theirs on pin 1, not in the middle."""
    part = sot23("Q1")
    pads = tuple(pad._replace(x=pad.x + 1.5, y=pad.y - 0.25) for pad in part.pads)
    detail = details(replace(part, pads=pads), recorded("C2132"))
    assert dict(your_facts(detail))["Origin"] == (
        "1.50 mm left, 0.25 mm down from the middle of your pads"
    )


@pytest.mark.parametrize("middle", [(0.0, 0.0), (-0.47, 0.0)])
def test_an_origin_is_told_from_the_middle_of_the_footprint(
    details: Callable[..., Any], middle: tuple[float, float]
) -> None:
    """A part at 45 degrees has another middle on the board, and the same footprint."""
    detail = replace(details(sot23("Q1"), recorded("C2132")), middle=middle)
    assert dict(your_facts(detail))["Origin"] == "the middle of your pads"
    assert dict(comparison_facts(detail))["Best fit at"] == (
        "0.10 mm right from the middle of your pads"
    )


def test_a_footprint_without_pads_has_no_middle(details: Callable[..., Any]) -> None:
    """Such as a logo that has an LCSC number by mistake."""
    detail = details(replace(sot23("Q1"), pads=()), recorded("C2132"))
    assert dict(your_facts(detail))["Origin"] == "your footprint has no pads"


def test_where_jlcs_origin_fits_best(details: Callable[..., Any]) -> None:
    """In the directions of the drawing, whose Y points down, whatever the CPL does."""
    part, record = sod323("D1", "KA"), recorded("C7502694")
    detail = details(part, record)
    solved = detail.comparison.solved

    def best_fit(**changes: Any) -> Optional[str]:
        """Return what is said once the pads lie on each other in another way."""
        moved = replace(solved, placement=replace(solved.placement, **changes))
        comparison = detail.comparison._replace(solved=moved)
        facts = comparison_facts(replace(detail, comparison=comparison))
        return dict(facts).get("Best fit at")

    assert best_fit() == "the middle of your pads"
    assert best_fit(offset_x=0.2, offset_y=-0.3) == (
        "0.20 mm left, 0.30 mm down from the middle of your pads"
    )
    # Worked out from pads without a known middle, it is not JLC's for sure.
    assert best_fit(centreless_pairs=1) is None


def test_a_part_whose_pads_all_miss_says_how_far(details: Callable[..., Any]) -> None:
    """The worst misfit would look like one that was never measured."""
    wide = two_pads("R1", "C25804", "Lib:Wide", 5.0, (0.8, 0.95))
    facts = dict(comparison_facts(details(wide, recorded("C25804"))))
    assert facts["Overlap"] == "0% on average, 0% at worst"
    assert facts["Pads apart"].endswith(" mm RMS")


def test_a_part_that_is_not_compared_has_few_facts(
    details: Callable[..., Any],
) -> None:
    """Nothing is claimed of data that has not come, or that EasyEDA does not have."""
    waiting = details(sot23("Q1"))
    assert jlc_facts(waiting) == [("Footprint", "not known yet")]
    assert comparison_facts(waiting) == []
    lost = replace(
        waiting, comparison=waiting.comparison._replace(problem="disk I/O error")
    )
    assert jlc_facts(lost) == [
        ("Footprint", "the stored data can't be read: disk I/O error")
    ]
    coming = replace(recorded("C2132"), pads=[], package_name="")
    assert jlc_facts(details(sot23("Q1"), coming)) == [
        ("Footprint", "unnamed"),
        ("Pads", "not known"),
    ]
    record = replace(coming, status="none", puuid="")
    unknown = details(sot23("Q1"), record)
    assert dict(jlc_facts(unknown))["Footprint"] == "EasyEDA has none"
    assert "Origin" not in dict(jlc_facts(unknown))
    assert "Turn" not in dict(comparison_facts(unknown))


def test_pads_that_cannot_be_read_are_counted_too(details: Callable[..., Any]) -> None:
    """The drawing lacks them, and they are why the part gets no turn."""
    record = recorded("C2132")
    some = details(sot23("Q1"), replace(record, pads=record.pads[:2], skipped_pads=1))
    assert dict(jlc_facts(some))["Pads"] == "2, and 1 that can't be read"
    assert "JLC's footprint has pads that could not be read." in summary(some)
    none = details(sot23("Q1"), replace(record, pads=[], skipped_pads=3))
    assert ("Pads", "3 that can't be read") in jlc_facts(none)
    assert "JLC's footprint has pads that could not be read." in summary(none)


def test_the_scope_names_the_parts_that_turn_as_well(
    details: Callable[..., Any],
) -> None:
    """They have the number and the pads in common."""
    part, record = sot23("Q1"), recorded("C2132")
    alone = details(part, record, others=[sot23("Q2", lcsc="C1")])
    assert scope(alone) == "It is kept in this project."
    others = [sot23(f"Q{number}") for number in range(2, 4)]
    assert scope(details(part, record, others=others)) == (
        "It is kept in this project, and turns Q2, Q3 too: "
        "the same part number on the same pads."
    )
    many = details(
        part, record, others=[sot23(f"Q{number}") for number in range(2, 10)]
    )
    assert "and turns Q2, Q3, Q4, Q5, Q6, Q7 and 2 more too: " in scope(many)
    assert "and turns Q2, Q3, Q4, Q5, Q6, Q7, Q8, Q9 too: " in scope(many, whole=True)
    copies = [replace(sot23(name), key=f"{name} again") for name in ("Q2", "Q1")]
    panel = details(part, record, others=[others[0], *copies])
    assert "and turns Q2, the other Q1 too: " in scope(panel)


@pytest.mark.parametrize(
    ("text", "turn"),
    [
        ("90", 90),
        (" 270° ", 270),
        ("+180", 180),
        ("-90", 270),
        ("360", 0),
        ("900", None),
        ("45", 45),
        ("", None),
        ("22.5", None),
        ("half", None),
    ],
)
def test_a_typed_turn_is_a_whole_number_of_degrees(text: str, turn: Any) -> None:
    """Anything else is refused rather than guessed at."""
    assert parse_turn(text) == turn

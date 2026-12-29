"""Tests for how the CPL's placements are described and grouped."""

from dataclasses import replace

import pytest

from jlcfootprint.controller import CheckedPart
from jlcfootprint.geometry import Pad
from jlcfootprint.kicad_adapter import BoardPart
from jlcfootprint.report import CplPlacement, Rule, grouped, summary_lines, turn_matters
from jlcfootprint.verdicts import FAILED, StoredVerdict

UNKNOWN = StoredVerdict("C1", "h", status="unknown", fit="no_data")


def part(numbers, name="Lib:Part", functions=("", "", "", "")):
    """Return a part whose pads have these numbers and pin functions, side by side."""
    pads = tuple(
        Pad(number, float(index), 0.0, 0.5, 0.5, 0.0, function)
        for index, (number, function) in enumerate(zip(numbers, functions))
    )
    return BoardPart("X1", "C1", name, False, 0.0, pads)


@pytest.mark.parametrize(
    ("board_part", "matters"),
    [
        (part("123"), True),
        (part("12"), False),
        (part("12", "LED_SMD:LED_0603_1608Metric"), True),
        (part("12", "Capacitor_SMD:CP_Elec_4x5.4"), True),
        (part("12", "easyeda2kicad:SOD-123_L2.7-W1.6-LS3.7-RD"), True),
        (part("12", "easyeda2kicad:CAP-SMD_BD6.3-L6.6-W6.6-LS7.3-RD"), True),
        (part("12", "easyeda2kicad:R0603"), False),
        (part("12", functions=("K", "A")), True),
        (part("12", functions=("1", "2")), False),
        (part("1122", "Button_Switch_SMD:SW_SPST_TL3342"), True),
        (part("12", "Connector_JST:JST_XH_B2B-XH-A_1x02_P2.50mm_Vertical"), True),
        (part("12", "easyeda2kicad:CONN-TH_B2B-XH-A-LF-SN"), True),
        (part("12", "My:SW_1x020"), False),
        (part("1"), False),
        (part("1111"), False),
        (part(["1", "", "", ""]), False),
        (part([]), False),
    ],
)
def test_a_wrong_turn_matters_when_it_can_connect_wrongly(board_part, matters):
    """Three pads always tell their ends apart, two on a connector or a polarized part."""
    assert turn_matters(CheckedPart(board_part, UNKNOWN)) is matters
    assert turn_matters(CheckedPart(board_part)) is matters


def test_a_wrong_turn_matters_where_jlcs_footprint_did_not_help():
    """A resistor's would have: JLC's data can say what the KiCad footprint does not."""
    undecided = replace(UNKNOWN, puuid="p")
    assert turn_matters(CheckedPart(part("12"), undecided))
    assert not turn_matters(CheckedPart(part("11"), undecided))
    assert not turn_matters(CheckedPart(part("12"), replace(undecided, status="green")))


def test_parts_placed_alike_are_one_group():
    """A group holds each reference once, whatever its place on a panel, and splits on any difference."""
    verdict = StoredVerdict("C1", "h", status="green", rotation=90)

    def placement(checked=verdict, at_origin=False, turn=0, name="Lib:Part"):
        return CplPlacement.of(
            CheckedPart(part("123", name), checked), at_origin, Rule(turn)
        )

    groups = grouped(
        [
            ("Q1", placement()),
            ("Q2", placement(turn=450)),
            ("Q1", placement()),
            ("Q3", placement()),
            ("Q4", placement(turn=90)),
            ("Q5", placement(replace(verdict, override_rotation=0))),
            ("Q6", placement(at_origin=True)),
            ("Q7", placement(name="Lib:Other")),
            ("Q8", placement(replace(verdict, override_rotation=90))),
        ]
    )
    assert list(groups.values()) == [
        ("Q1", "Q3"),
        ("Q2", "Q4"),
        ("Q5",),
        ("Q6",),
        ("Q7",),
        ("Q8",),
    ]
    assert [group.turn for group in groups] == [90, 90, 0, 90, 90, 90]


def test_equal_parts_at_other_angles_are_one_group():
    """Rounding changes the last digits of what was measured, and so the pads' hash."""
    one = StoredVerdict("C1", "h1", status="red", fit="count", residual_mm=0.4)
    other = replace(one, footprint_hash="h2", residual_mm=0.4000001, notes="other")
    first, second = (
        CplPlacement.of(CheckedPart(part("123"), each), False, Rule())
        for each in (one, other)
    )
    assert grouped([("Q1", first), ("Q2", second)]) == {first: ("Q1", "Q2")}


DERIVED = StoredVerdict("C1", "h", status="green", rotation=180)
REFUSED = StoredVerdict("C1", "h", status="red", fit="count")


@pytest.mark.parametrize(
    ("verdict", "at_origin", "rule", "line"),
    [
        (
            DERIVED,
            False,
            Rule(180),
            "C1 on Part: turned 180° to match JLC's footprint: Q1, Q2",
        ),
        (
            DERIVED,
            True,
            Rule(),
            "C1 on Part: turned 180° to match JLC's footprint, at JLC's package "
            "origin (your correction rules would have left it as it is): Q1, Q2",
        ),
        (
            replace(DERIVED, rotation=0),
            False,
            Rule(-90, (1.0, -0.25)),
            "C1 on Part: turned 0° to match JLC's footprint (your correction rules "
            "would have turned it 270° and moved it 1/-0.25 mm): Q1, Q2",
        ),
        (
            DERIVED,
            False,
            Rule(180, (0.5, 0.0)),
            "C1 on Part: turned 180° to match JLC's footprint (your correction rules "
            "would have turned it 180° and moved it 0.5/0 mm): Q1, Q2",
        ),
        (
            replace(DERIVED, override_rotation=90),
            False,
            None,
            "C1 on Part: turned 90° as you set it (your correction rules would have "
            "left it as it is): Q1, Q2",
        ),
        (
            replace(DERIVED, override_rotation=-90),
            False,
            Rule(270),
            "C1 on Part: turned -90° as you set it: Q1, Q2",
        ),
        (
            replace(DERIVED, rotation=0),
            False,
            None,
            "C1 on Part: turned 0° to match JLC's footprint: Q1, Q2",
        ),
        (
            REFUSED,
            False,
            None,
            "C1 on Part: it does not fit JLC's footprint; it keeps KiCad's angle, "
            "as no correction rule matches it: Q1, Q2",
        ),
        (
            REFUSED,
            False,
            Rule(-90, (0.5, 0.0)),
            "C1 on Part: it does not fit JLC's footprint; your correction rule for "
            "its footprint turned it 270° and moved it 0.5/0 mm: Q1, Q2",
        ),
        (
            UNKNOWN,
            False,
            Rule(0, source="lcsc"),
            "C1 on Part: the check could not tell its rotation; your correction rule "
            "for the part number left it as it is: Q1, Q2",
        ),
    ],
)
def test_the_log_says_what_the_cpl_does_with_each_group(verdict, at_origin, rule, line):
    """Of a part the check turned, the rules are named only where they differ."""
    placement = CplPlacement.of(CheckedPart(part("123"), verdict), at_origin, rule)
    assert summary_lines({placement: ("Q1", "Q2")}) == [line]


def test_a_part_without_a_number_is_listed_too():
    """The log leaves no placed part out."""
    placement = CplPlacement.of(
        CheckedPart(replace(part("123"), lcsc="")), False, Rule(90, source="val")
    )
    assert summary_lines({placement: ("Q1",)}) == [
        "- on Part: no LCSC number to check it by; your correction rule for its value "
        "turned it 90°: Q1"
    ]


@pytest.mark.parametrize(
    ("verdict", "problem"),
    [
        (StoredVerdict("C1", "h"), "JLC's footprint has not arrived"),
        (
            StoredVerdict("C1", "h", status=FAILED, notes="HTTP 500"),
            "JLC's footprint could not be checked",
        ),
        (UNKNOWN, "the check could not tell its rotation"),
        (REFUSED, "it does not fit JLC's footprint"),
        (replace(REFUSED, fit=None), "EasyEDA's data on it contradicts itself"),
        (replace(REFUSED, fit="no_data"), "EasyEDA's data on it contradicts itself"),
        (replace(REFUSED, override_rotation=0), ""),
        (DERIVED, ""),
    ],
)
def test_a_part_left_to_the_rules_has_a_reason(verdict, problem):
    """A part judged, or set by the user, has none."""
    placement = CplPlacement.of(CheckedPart(part("123"), verdict), False, Rule())
    assert placement.problem == problem


@pytest.mark.parametrize(
    ("changes", "caveat"),
    [
        ({}, ""),
        (
            {"status": "yellow", "polarity_light": "yellow", "body_excess_mm": 1.0},
            "JLC's pin-1 marker will sit on the other terminal",
        ),
        ({"body_excess_mm": 1.25}, "JLC's body is 1.25 mm larger than the courtyard"),
        ({"status": "yellow"}, "it fits JLC's footprint, but not in every way"),
        ({"status": "yellow", "override_rotation": 0}, ""),
        ({"status": "red", "polarity_light": "yellow"}, ""),
    ],
)
def test_only_a_part_the_check_turned_has_a_caveat(changes, caveat):
    """The remarks are about the derived turn, so an override silences them."""
    checked = CheckedPart(part("123"), replace(DERIVED, **changes))
    assert CplPlacement.of(checked, False, Rule()).caveat == caveat

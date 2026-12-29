"""Tests for how the CPL's placements are described and grouped."""

from dataclasses import replace

import pytest

from jlcfootprint.controller import CheckedPart
from jlcfootprint.geometry import Pad
from jlcfootprint.kicad_adapter import BoardPart
from jlcfootprint.report import CplPlacement, Rule, grouped, turn_matters
from jlcfootprint.verdicts import StoredVerdict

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
        ]
    )
    assert list(groups.values()) == [
        ("Q1", "Q3"),
        ("Q2", "Q4"),
        ("Q5",),
        ("Q6",),
        ("Q7",),
    ]
    assert [group.turn for group in groups] == [90, 90, 0, 90, 90]

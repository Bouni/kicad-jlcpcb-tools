"""What the parts list's JLC column shows of a part, and how its hover text explains it."""

from __future__ import annotations

from dataclasses import replace

import pytest

from jlcfootprint.controller import CheckedPart
from jlcfootprint.kicad_adapter import BoardPart
from jlcfootprint.presentation import (
    ASK_AGAIN,
    BLANK,
    CAUTION,
    GOOD,
    NO_DATA,
    OVERRIDE,
    UNKNOWN,
    WAITING,
    WRONG,
    sign_of,
)
from jlcfootprint.report import CplPlacement, Rule
from jlcfootprint.verdicts import FAILED, StoredVerdict

GREEN = StoredVerdict("C1", "h", status="green", rotation=180)
RED = StoredVerdict(
    "C1", "h", status="red", fit="count", notes="3 pads here, 5 in JLC's footprint"
)
UNSURE = StoredVerdict("C1", "h", status="unknown", notes="no pin-1 mark to go by")
LOST = StoredVerdict("C1", "h", status=FAILED, notes="HTTP 500")
PENDING = StoredVerdict("C1", "h")
NO_RULE = "It keeps KiCad's angle, as no correction rule matches it."


def _placement(verdict, rule=None):
    """Return how the CPL places a part with this verdict and this correction rule."""
    part = BoardPart("Q1", "C1", "Lib:SOT-23", False, 0.0, ())
    return CplPlacement.of(CheckedPart(part, verdict), False, rule)


@pytest.mark.parametrize(
    ("verdict", "rule", "sign", "lines"),
    [
        (None, Rule(90), BLANK, []),
        (GREEN, Rule(180), GOOD, ["Turned 180° to match JLC's footprint."]),
        (
            GREEN,
            Rule(90, source="val"),
            GOOD,
            [
                "Turned 180° to match JLC's footprint.",
                "Your correction rule for its value says 90°. It is not applied.",
            ],
        ),
        (GREEN, None, GOOD, ["Turned 180° to match JLC's footprint."]),
        (
            GREEN,
            Rule(180, (0.5, -0.25), "lcsc"),
            CAUTION,
            [
                "Turned 180° to match JLC's footprint.",
                "Your correction rule for the part number says 180°, moved 0.5/-0.25 mm. "
                "It is not applied.",
            ],
        ),
        (
            GREEN,
            Rule(-180, source="lcsc"),
            GOOD,
            ["Turned 180° to match JLC's footprint."],
        ),
        (
            replace(GREEN, status="yellow", notes="pad 3 is 0.2 mm off"),
            None,
            CAUTION,
            ["Turned 180° to match JLC's footprint.", "Pad 3 is 0.2 mm off."],
        ),
        (
            replace(GREEN, body_excess_mm=1.5),
            None,
            CAUTION,
            [
                "Turned 180° to match JLC's footprint.",
                "JLC's body is 1.5 mm larger than the courtyard.",
            ],
        ),
        (
            RED,
            Rule(90, source="ref"),
            WRONG,
            [
                "3 pads here, 5 in JLC's footprint.",
                "Your correction rule for its reference places it: 90°.",
            ],
        ),
        (
            replace(RED, notes=None),
            None,
            WRONG,
            ["It does not fit JLC's footprint.", NO_RULE],
        ),
        (
            replace(RED, fit=None, notes=None),
            None,
            WRONG,
            ["EasyEDA's data on it contradicts itself.", NO_RULE],
        ),
        (UNSURE, None, UNKNOWN, ["No pin-1 mark to go by.", NO_RULE]),
        (
            UNSURE,
            Rule(270, source="lcsc"),
            UNKNOWN,
            [
                "No pin-1 mark to go by.",
                "Your correction rule for the part number places it: 270°.",
            ],
        ),
        (
            LOST,
            None,
            NO_DATA,
            ["JLC's footprint could not be checked: HTTP 500.", NO_RULE, ASK_AGAIN],
        ),
        (PENDING, None, WAITING, ["JLC's footprint has not arrived.", NO_RULE]),
        (
            replace(GREEN, override_rotation=180, override_note="checked on the bench"),
            Rule(0, source="lcsc"),
            OVERRIDE,
            [
                "Turned 180° as you set it.",
                "Your note: checked on the bench",
                "JLC's footprint gives the same turn.",
                "Your correction rule for the part number says 0°. It is not applied.",
            ],
        ),
        (
            replace(GREEN, override_rotation=0),
            None,
            OVERRIDE,
            ["Turned 0° as you set it.", "JLC's footprint gives 180°."],
        ),
        (
            replace(RED, override_rotation=90),
            None,
            OVERRIDE,
            ["Turned 90° as you set it.", "3 pads here, 5 in JLC's footprint."],
        ),
        (
            replace(PENDING, override_rotation=90),
            None,
            OVERRIDE,
            ["Turned 90° as you set it.", "JLC's footprint has not arrived."],
        ),
    ],
)
def test_a_part_gets_the_sign_of_its_state_and_a_text_that_explains_it(
    verdict, rule, sign, lines
):
    """The user's own turn comes first, then JLC's, then what kept the check from one."""
    assert sign_of(_placement(verdict, rule)) == sign._replace(help="\n".join(lines))


def test_the_text_names_both_footprints_once_jlcs_is_known():
    """Which two were compared is the first thing to look at when they don't fit."""
    text = sign_of(_placement(RED), "SOT-23-5").help
    assert text.endswith(f"{NO_RULE}\nJLC's footprint: SOT-23-5\nYours: SOT-23")
    assert sign_of(_placement(None), "SOT-23-5") == BLANK


def test_rules_that_cannot_be_read_are_not_said_to_be_missing():
    """The angle Generate would use is not known then, unless the check gives one."""
    assert sign_of(_placement(UNSURE), rules_known=False).help == (
        "No pin-1 mark to go by.\nYour correction rules can't be read."
    )
    assert sign_of(_placement(GREEN), rules_known=False) == sign_of(_placement(GREEN))


def test_the_parts_that_need_a_look_sort_first():
    """Each state has a place of its own, and no two look the same."""
    order = [WRONG, CAUTION, UNKNOWN, NO_DATA, WAITING, GOOD, OVERRIDE, BLANK]
    assert [sign.rank for sign in order] == list(range(8))
    assert len({(sign.glyph, sign.tone) for sign in order}) == 8

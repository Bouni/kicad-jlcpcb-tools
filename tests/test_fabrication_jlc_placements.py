"""The CPL while the JLC footprint check places the parts, over real records and a real store."""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from jlcfootprint.controller import CheckedPart
from jlcfootprint.kicad_adapter import board_part
from jlcfootprint.verdicts import StoredVerdict
from tests.fabrication_test_support import (
    make_exporter,
    make_footprint,
    mm,
    modules as fabrication_modules,
    read_cpl,
)

modules = fabrication_modules

DERIVED = StoredVerdict(
    "C123", "h", status="green", rotation=180, origin_dx_mm=0.5, origin_dy_mm=0.25
)
REFUSED = StoredVerdict("C123", "h", status="red", fit="count", rotation=None)
OVERRIDDEN = StoredVerdict("C123", "h", status="red", override_rotation=90)


@pytest.fixture
def exporter(modules: SimpleNamespace, tmp_path: Path) -> Any:
    """Return a generator over two assigned parts on top, one turned, and one on the bottom."""
    made = make_exporter(
        modules,
        tmp_path,
        make_footprint("U1", "top", 0, mm(10, 20)),
        make_footprint("U2", "top", 90, mm(10, 20)),
        make_footprint("U3", "bottom", 0, mm(10, 20)),
    )
    made.parent.settings.setdefault("jlcfootprint", {})
    return made


def judged(**verdicts: Optional[StoredVerdict]) -> Any:
    """Return a check giving each reference its verdict."""

    def check(board: Any) -> dict[str, CheckedPart]:
        return {
            component.key: CheckedPart(
                board_part(component), verdicts.get(component.reference, DERIVED)
            )
            for component in board.components
        }

    return check


def placed(output: Any) -> dict[str, tuple[float, float, float]]:
    """Return each line's X, Y and angle by reference."""
    return {
        row[0]: (float(row[3]), float(row[4]), row[5] % 360) for row in output.cpl_rows
    }


def test_the_rules_place_only_the_parts_the_check_gives_no_turn(
    exporter: Any, modules: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """An override or a derived turn is added alone; a refused part gets its rule whole."""
    rules = (modules.data.LcscCorrection("C123", 270, (1.0, 2.0)),)
    caplog.set_level("INFO")
    output = exporter.begin_ordinary_generation(
        rules, judged(U1=DERIVED, U2=OVERRIDDEN, U3=REFUSED)
    )
    assert placed(output) == {
        "U1": (10.0, -20.0, 180.0),
        "U2": (10.0, -20.0, 180.0),
        "U3": (11.0, -18.0, 90.0),
    }
    assert "Fixed rotation of U3" in caplog.text
    assert "Fixed rotation of U1" not in caplog.text
    exporter.write_cpl(output.cpl_rows)
    assert [row["Mid X"] for row in read_cpl(exporter)] == [
        "10.000000",
        "10.000000",
        "11.000000",
    ]


def test_a_turn_of_zero_is_a_turn(exporter: Any, modules: SimpleNamespace) -> None:
    """JLC's footprint or the user says the part is right as it is, whatever its rule."""
    rules = (modules.data.LcscCorrection("C123", 270, (1.0, 2.0)),)
    as_drawn = replace(DERIVED, rotation=0)
    kept = replace(REFUSED, override_rotation=0)
    output = exporter.begin_ordinary_generation(rules, judged(U1=as_drawn, U2=kept))
    assert placed(output) == {
        "U1": (10.0, -20.0, 0.0),
        "U2": (10.0, -20.0, 90.0),
        "U3": (10.0, -20.0, 0.0),
    }


@pytest.mark.parametrize("verdict", [REFUSED, StoredVerdict("C123", "h"), None])
def test_a_part_without_a_turn_gets_the_line_it_has_without_the_check(
    exporter: Any, modules: SimpleNamespace, verdict: Optional[StoredVerdict]
) -> None:
    """The setting takes nothing away from a part JLC's data says nothing about."""
    exporter.parent.settings["jlcfootprint"]["exact_origin"] = True
    rules = (
        modules.data.Correction("^U1$", 90, (0.0, 0.0)),
        modules.data.LcscCorrection("C123", 180, (0.5, 0.0)),
    )
    checked = exporter.begin_ordinary_generation(
        rules, judged(U1=verdict, U2=verdict, U3=verdict)
    )
    exporter.end_ordinary_generation()
    assert checked.cpl_rows == exporter.begin_ordinary_generation(rules).cpl_rows
    exporter.end_ordinary_generation()
    unmatched = exporter.begin_ordinary_generation(
        (), judged(U1=verdict, U2=verdict, U3=verdict)
    )
    exporter.end_ordinary_generation()
    assert unmatched.cpl_rows == exporter.begin_ordinary_generation(()).cpl_rows


def test_a_part_goes_to_jlcs_package_origin_only_when_the_setting_says_so(
    exporter: Any,
) -> None:
    """The origin turns and mirrors with the part; one without an origin stays on its pads."""
    exporter.parent.settings["jlcfootprint"]["exact_origin"] = True
    output = exporter.begin_ordinary_generation((), judged(U1=REFUSED))
    points = placed(output)
    assert points["U1"][:2] == (10.0, -20.0)
    # A quarter turn takes the origin's +X to the board's up, so Y falls in
    # KiCad and rises in the file.
    assert points["U2"][:2] == (10.25, -19.5)
    assert points["U3"][:2] == (10.5, -19.75)
    assert [placement.at_origin for _name, placement in output.jlc_placements] == [
        False,
        True,
        True,
    ]


def test_each_placement_names_the_rule_that_matches_the_part(
    exporter: Any, modules: SimpleNamespace
) -> None:
    """The rule is found as it is without the check, whether it places the part or not."""
    exporter.parent.board.footprints[2].lcsc = ""
    rules = (modules.data.LcscCorrection("C123", 450, (1.0, 2.0)),)
    output = exporter.begin_ordinary_generation(rules, judged(U2=REFUSED, U3=None))
    (first, one), (second, two), (third, three) = output.jlc_placements
    assert (first, second, third) == ("U1", "U2", "U3")
    assert (one.lcsc, one.verdict, one.turn) == ("C123", DERIVED, 180)
    assert (two.verdict, two.turn) == (REFUSED, None)
    assert one.rule == two.rule == (90, (1.0, 2.0), "lcsc")
    assert (three.lcsc, three.turn, three.rule) == ("", None, None)


def test_rules_that_cannot_be_read_stop_a_cpl_with_or_without_a_check(
    exporter: Any,
) -> None:
    """Which parts need them is known only once the check has judged the board."""
    for check in (None, judged()):
        with pytest.raises(TypeError, match="immutable tuple"):
            exporter.begin_ordinary_generation(None, check)


def test_only_the_parts_the_cpl_places_are_reported(exporter: Any) -> None:
    """A part the CPL leaves out needs no verdict."""
    exporter.parent.board.footprints[0].dnp = True
    exporter.parent.board.footprints[1].attributes = 4  # not in the position file
    output = exporter.begin_ordinary_generation((), judged())
    assert [name for name, _placement in output.jlc_placements] == ["U3"]


def test_without_a_check_the_rules_place_the_parts(
    exporter: Any, modules: SimpleNamespace
) -> None:
    """Nothing about the CPL changes while the setting is off, whatever the other one says."""
    exporter.parent.settings["jlcfootprint"]["exact_origin"] = True
    rules = (modules.data.LcscCorrection("C123", 270, (1.0, 2.0)),)
    output = exporter.begin_ordinary_generation(rules)
    assert placed(output)["U1"] == (11.0, -22.0, 270.0)
    assert output.jlc_placements == ()

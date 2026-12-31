"""JLC's package origin: the pure function, the origin on real parts and the gate."""

import math

import pytest

from jlcfootprint.fit import Placement, align, centreless, package_origin, pair_by_name
from jlcfootprint.geometry import Pad, easyeda_pads_to_mm, pad_box_centre
from jlcfootprint.records import SymbolPin
from jlcfootprint.resolver import APPLIED_STATUSES, Verdict, resolve
from tools.jlcfootprint import validate_board as validator
from tools.jlcfootprint.kicad_library import footprints_available, library_pads

from .jlcfootprint_support import recorded
from .test_jlcfootprint_validate import board_file, footprint_text

TRUTH_HEADER = "reference,observed_rotation,origin_dx_mm,origin_dy_mm\n"


def placement(rotation_deg: int, offset_x: float, offset_y: float) -> Placement:
    """Return a solved placement with the given angle and translation."""
    return Placement(
        rotation_deg=rotation_deg,
        offset_x=offset_x,
        offset_y=offset_y,
        is_mirrored=False,
        is_underdetermined=False,
        residual=0.0,
        angular_rms=0.0,
        matched=2,
    )


def turned(rotation_deg: int, x: float, y: float) -> tuple:
    """Return ``(x, y)`` turned by the angle in the solver's Y-down math frame."""
    theta = math.radians(rotation_deg)
    cos, sin = math.cos(theta), math.sin(theta)
    return (x * cos - y * sin, x * sin + y * cos)


# ----------------------------------------------------------------------------
# The pure origin
# ----------------------------------------------------------------------------


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_the_origin_is_the_placement_run_backwards_from_the_drawing_origin(rotation):
    """At every snapped angle the origin is the point the placement maps onto (0, 0)."""
    solved = placement(rotation, 1.5, -0.25)

    origin = package_origin(solved)

    # Forward: jlc = R(theta) * origin + offset must land on the drawing's (0, 0).
    forward = turned(rotation, *origin)
    assert forward[0] + solved.offset_x == pytest.approx(0.0, abs=1e-12)
    assert forward[1] + solved.offset_y == pytest.approx(0.0, abs=1e-12)


def test_a_placement_with_no_translation_puts_the_origin_on_the_footprint_origin():
    """A drawing already centred on the footprint's origin derives (0, 0)."""
    assert package_origin(placement(90, 0.0, 0.0)) == (0.0, 0.0)


def test_a_verdict_without_a_placement_or_a_fit_has_no_origin():
    """Red and unknown verdicts carry no origin, whatever the placement said."""
    assert Verdict().origin is None
    unfitted = Verdict(status="red", placement=placement(0, 1.0, 1.0))
    assert unfitted.origin is None
    assert Verdict(status="unknown", placement=placement(0, 1.0, 1.0)).origin is None
    fitted = Verdict(status="yellow", placement=placement(0, 1.0, 1.0))
    assert fitted.origin == package_origin(fitted.placement)


# ----------------------------------------------------------------------------
# The origin on real parts
# ----------------------------------------------------------------------------


needs_footprints = pytest.mark.skipif(
    not footprints_available(), reason="KiCad library footprints unavailable"
)


@needs_footprints
def test_a_pin_one_origin_footprint_reads_its_origin_away_from_the_footprint_origin():
    """A DIP-8 numbered from pin 1 puts JLC's centred drawing a row and a half away."""
    pads = library_pads("Package_DIP", "DIP-8_W7.62mm")
    record = recorded("C46749")

    verdict = resolve(
        pads,
        "DIP-8_W7.62mm",
        record.status,
        record.package_name,
        easyeda_pads_to_mm(record.pads),
        record.symbol_pins,
    )

    assert verdict.status == "green"
    origin = verdict.origin
    assert origin is not None
    # KiCad's origin sits on pad 1; JLC's drawing is centred, which is 1.5 pitches
    # along the row and half the row spacing across it.
    assert origin[0] == pytest.approx(3.81, abs=0.005)
    assert origin[1] == pytest.approx(3.81, abs=0.005)
    assert pad_box_centre(pads) == pytest.approx(origin, abs=0.005)


@needs_footprints
def test_a_dpak_reads_its_origin_well_off_the_pad_box_centre():
    """TO-252-2 is the case the preview settles: JLC's origin is 0.72 mm from the box."""
    pads = library_pads("Package_TO_SOT_SMD", "TO-252-2")
    record = recorded("C58069")

    verdict = resolve(
        pads,
        "TO-252-2",
        record.status,
        record.package_name,
        easyeda_pads_to_mm(record.pads),
        record.symbol_pins,
    )

    origin = verdict.origin
    centre = pad_box_centre(pads)
    assert origin == pytest.approx((-1.565, 0.0), abs=0.005)
    assert origin[0] - centre[0] == pytest.approx(-0.725, abs=0.005)


def test_a_bottom_part_derives_the_same_origin_as_the_same_part_on_top(tmp_path):
    """The validator un-mirrors a bottom footprint, so both sides read one origin."""
    body = footprint_text("Q1", "F.Cu", 0) + footprint_text(
        "Q2", "B.Cu", 0, mirror=True
    )

    rows = {
        row["reference"]: row
        for row in validator.evaluate(
            board_file(tmp_path, body), validator.DEFAULT_FIXTURES
        )
    }

    top = rows["Q1"]["verdict"].origin
    bottom = rows["Q2"]["verdict"].origin
    assert top is not None
    assert bottom == pytest.approx(top, abs=1e-9)


def test_the_solver_and_the_origin_agree_on_a_hand_built_offset_drawing():
    """A drawing whose origin is 0.2 mm off the pads derives exactly that offset."""
    kicad = [Pad("1", -1.0, 0.0, 0.6, 0.6), Pad("2", 1.0, 0.0, 0.6, 0.6)]
    # The same two pads, drawn 0.2 mm to the left of JLC's own origin.
    jlc = [Pad("1", -1.2, 0.0, 0.6, 0.6), Pad("2", 0.8, 0.0, 0.6, 0.6)]

    matched_k, matched_j, _ = pair_by_name(kicad, jlc)
    origin = package_origin(align(matched_k, matched_j))

    assert origin == pytest.approx((0.2, 0.0), abs=1e-9)


# ----------------------------------------------------------------------------
# Centreless pads: a position that need not be the copper's centre
# ----------------------------------------------------------------------------


def lead(number: str, x: float, y: float) -> Pad:
    """Return one PG-TSDSON-8-FL lead pad as a KiCad footprint draws it."""
    return Pad(number, x, y, 1.1, 0.4, shape="roundrect")


def custom(number: str, x: float, y: float) -> Pad:
    """Return a custom pad as the readers give it: its anchor, at an anchor-sized size."""
    return Pad(number, x, y, 0.000001, 0.000001, shape="custom")


def jlc_rect(
    number: str, x: float, y: float, width: float, height: float, rotation: float
) -> Pad:
    """Return one JLC pad as easyeda_pads_to_mm gives it."""
    return Pad(number, x, y, width, height, rotation, shape="RECT")


# An Infineon PG-TSDSON-8-FL footprint (Bouni/kicad-jlcpcb-tools#901) that draws the
# drain pad and the source bar as custom pads anchored at a corner of their copper:
# the drain's copper box is centred at (0.357, 0) and the bar's at (-1.1, -0.325).
TSDSON_PADS = [
    lead("1", -1.45, -0.975),
    lead("2", -1.45, -0.325),
    lead("3", -1.45, 0.325),
    custom("3", -0.9, 0.525),
    lead("4", -1.45, 0.975),
    lead("5", 1.45, 0.975),
    lead("6", 1.45, 0.325),
    lead("7", 1.45, -0.325),
    custom("8", 1.212, -1.175),
    lead("8", 1.45, -0.975),
]
# JLC's drawing for C3279301, TSDSON-8-FL_L3.3-W3.3-P0.65-BL, in millimetres.
TSDSON_JLC = [
    jlc_rect("1", -0.9749, 1.5004, 0.35, 1.0, 180.0),
    jlc_rect("2", -0.3249, 1.5004, 0.35, 1.0, 180.0),
    jlc_rect("3", 0.3249, 1.5004, 0.35, 1.0, 180.0),
    jlc_rect("4", 0.9749, 1.5004, 0.35, 1.0, 180.0),
    jlc_rect("5", 0.9751, -1.5004, 0.35, 0.9, 180.0),
    jlc_rect("6", 0.3251, -1.5004, 0.35, 0.9, 180.0),
    jlc_rect("7", -0.3249, -1.5004, 0.35, 0.9, 180.0),
    jlc_rect("8", -0.9751, -1.5004, 0.35, 0.9, 180.0),
    jlc_rect("8", 0.0051, -0.3851, 1.7, 2.3, 270.0),
    jlc_rect("3", -0.3051, 1.2499, 0.5, 1.6, 270.0),
]
# JLC's drawing for C20069145, SOT-89-3_L4.5-W2.5-P1.50-LS4.0-BR: the tab and the
# middle lead are one polygon pad, named at a point 0.81 mm from its outline's box.
SOT89_JLC = [
    Pad("2", -1.3562, 0.0001, 5.377, 1.9, shape="POLY"),
    Pad("3", 1.3562, -1.5, 1.575, 0.672, shape="RECT"),
    Pad("1", 1.3562, 1.5, 1.575, 0.672, shape="RECT"),
]


def resolve_tsdson() -> Verdict:
    """Resolve the #901 TSDSON footprint against JLC's drawing."""
    return resolve(
        TSDSON_PADS,
        "INFINEON-PG-TSDSON-8-FL",
        "ok",
        "TSDSON-8-FL_L3.3-W3.3-P0.65-BL",
        TSDSON_JLC,
        [],
    )


def test_a_verdict_whose_pairs_include_a_centreless_pad_has_no_origin():
    """Solved on the corner anchors, the TSDSON's placement moves JLC's origin, so the pad box stands."""
    verdict = resolve_tsdson()

    assert (verdict.status, verdict.rotation) == ("green", 270)
    assert verdict.placement is not None
    # Pads 3 and 8 are each a lead and a custom pad, so all four of their pairs.
    assert verdict.placement.centreless_pairs == 4
    # Both footprints' leads are centred on their origins, so a placement on the
    # copper would carry JLC's origin onto the footprint's; the two corner
    # anchors pull it to (0.12, -0.04).
    assert package_origin(verdict.placement) == pytest.approx(
        (0.118, -0.035), abs=0.005
    )
    assert verdict.origin is None
    plain = Verdict(status="green", placement=placement(0, 1.0, 1.0))
    assert plain.origin is not None


def test_a_custom_tab_on_the_other_side_is_not_passed():
    """The grading skips a custom pad, so only its pull on the placement shows that it misses."""
    leads = [
        Pad("1", -1.0, -0.65, 0.6, 0.4, shape="rect"),
        Pad("2", -1.0, 0.65, 0.6, 0.4, shape="rect"),
        Pad("3", 1.0, 0.65, 0.6, 0.4, shape="rect"),
        Pad("4", 1.0, -0.65, 0.6, 0.4, shape="rect"),
    ]
    kicad = [*leads, Pad("5", 0.0, -2.0, 2.0, 1.0, shape="custom")]
    jlc = [pad._replace(shape="RECT") for pad in leads]

    for tab_y, expected in ((-2.0, "green"), (2.0, "red"), (3.0, "red")):
        verdict = resolve(
            kicad,
            "X",
            "ok",
            "SOT-X",
            [*jlc, Pad("5", 0.0, tab_y, 2.0, 1.0, shape="RECT")],
            [],
        )
        assert verdict.status == expected, tab_y


def test_a_jlc_polygon_pad_withholds_a_green_verdicts_origin():
    """A pin paired with an EasyEDA polygon pad leaves a green verdict with no origin."""
    kicad = [
        Pad("1", -1.0, -0.65, 0.6, 0.4, shape="rect"),
        Pad("2", -1.0, 0.65, 0.6, 0.4, shape="rect"),
        Pad("3", 1.0, 0.65, 0.6, 0.4, shape="rect"),
        Pad("4", 1.0, -0.65, 0.6, 0.4, shape="rect"),
        Pad("5", 0.0, -2.0, 2.0, 1.0, shape="rect"),
    ]
    jlc = [pad._replace(shape="RECT") for pad in kicad]

    plain = resolve(kicad, "X", "ok", "SOT-X", jlc, [])
    poly = resolve(
        kicad, "X", "ok", "SOT-X", [*jlc[:4], jlc[4]._replace(shape="POLY")], []
    )

    assert (plain.status, plain.rotation) == ("green", 0)
    assert plain.origin == pytest.approx((0.0, 0.0), abs=1e-9)
    assert (poly.status, poly.rotation) == ("green", 0)
    assert poly.placement is not None
    assert poly.placement.centreless_pairs == 1
    assert poly.origin is None


@pytest.mark.parametrize(
    ("shape", "expected"),
    [
        ("custom", True),
        ("POLY", True),
        ("POLYGON", True),
        ("RECT", False),
        ("roundrect", False),
    ],
)
def test_custom_and_both_easyeda_polygon_shapes_are_centreless(shape, expected):
    """KiCad's custom pads and EasyEDA Pro's POLY and classic POLYGON pads, nothing else."""
    assert centreless(Pad("1", 0.0, 0.0, 1.0, 1.0, shape=shape)) is expected


def test_a_mirrored_numbering_is_still_caught_when_the_other_pads_are_one_row():
    """A reflection across one row of leads fits it exactly, so the custom tab is what tells."""
    kicad = [
        Pad("1", -2.0, -1.5, 1.2, 0.8, shape="roundrect"),
        Pad("2", -2.0, 0.0, 1.2, 0.8, shape="roundrect"),
        Pad("3", -2.0, 1.5, 1.2, 0.8, shape="roundrect"),
        Pad("4", 1.0, 0.0, 2.0, 3.0, shape="custom"),
    ]
    jlc = [
        Pad("1", -2.0, 1.5, 1.2, 0.8, shape="RECT"),
        Pad("2", -2.0, 0.0, 1.2, 0.8, shape="RECT"),
        Pad("3", -2.0, -1.5, 1.2, 0.8, shape="RECT"),
        Pad("4", 1.0, 0.0, 2.0, 3.0, shape="RECT"),
    ]

    mirrored = resolve(kicad, "X", "ok", "SOT-X", jlc, [])
    swapped = {"1": "3", "3": "1"}
    same = resolve(
        kicad,
        "X",
        "ok",
        "SOT-X",
        [pad._replace(number=swapped.get(pad.number, pad.number)) for pad in jlc],
        [],
    )

    assert (mirrored.status, mirrored.fit) == ("red", "mirror")
    assert (same.status, same.rotation) == ("green", 0)


@needs_footprints
def test_a_sot89_tab_decides_which_way_round():
    """KiCad's SOT-89-3 anchors its tab on the lead row and JLC's polygon tab is named across from it.

    Pins 1 and 3 alone fit JLC's drawing at 180 degrees and its mirror at 0 equally
    well: only the tab says which side the package is on, and neither footprint's
    tab gives its copper.  Neither numbering passes, and neither carries an origin.
    """
    kicad = library_pads("Package_TO_SOT_SMD", "SOT-89-3")
    swapped = {"1": "3", "3": "1"}

    for jlc in (
        SOT89_JLC,
        [pad._replace(number=swapped.get(pad.number, pad.number)) for pad in SOT89_JLC],
    ):
        verdict = resolve(
            kicad,
            "Package_TO_SOT_SMD:SOT-89-3",
            "ok",
            "SOT-89-3_L4.5-W2.5-P1.50-LS4.0-BR",
            jlc,
            [],
        )
        assert verdict.status == "red"
        assert verdict.placement is not None
        assert verdict.placement.centreless_pairs == 1
        assert verdict.origin is None


def test_a_mirrored_numbering_is_caught_when_duplicates_could_pair_either_way():
    """Two pads 3 either side of pins 1 and 2 and a custom pad 4 still show a mirrored numbering."""
    kicad = [
        Pad("1", -2.0, -1.0, 0.6, 0.4, shape="roundrect"),
        Pad("2", -2.0, 1.0, 0.6, 0.4, shape="roundrect"),
        Pad("3", -3.0, 0.0, 0.6, 0.4, shape="roundrect"),
        Pad("3", -1.0, 0.0, 0.6, 0.4, shape="roundrect"),
        custom("4", 1.0, 0.0),
    ]
    jlc = [Pad(pad.number, pad.x, pad.y, 0.6, 0.4, shape="RECT") for pad in kicad]

    mirrored = resolve(
        kicad, "X", "ok", "SOT-X", [pad._replace(y=-pad.y) for pad in jlc], []
    )
    same = resolve(kicad, "X", "ok", "SOT-X", jlc, [])

    assert (mirrored.status, mirrored.fit) == ("red", "mirror")
    assert (same.status, same.rotation) == ("green", 0)


WHOLE_DIODE = [
    Pad("1", -2.0, 0.0, 1.5, 2.0, 0.0, "K", shape="rect"),
    Pad("2", 2.0, 0.0, 1.5, 2.0, 0.0, "A", shape="rect"),
]


def split_terminal(number: str, x: float, function: str, shape: str) -> list[Pad]:
    """Return a terminal drawn as two like pads, the smaller of them shaped ``shape``."""
    return [
        Pad(number, x, 0.5, 1.5, 1.0, 0.0, function, shape="rect"),
        Pad(number, x, -0.3, 1.5, 0.9, 0.0, function, shape=shape),
    ]


@pytest.mark.parametrize(
    ("kicad", "jlc"),
    [
        # A centreless pad that is not the one that pairs, on either side.
        (WHOLE_DIODE, [WHOLE_DIODE[0], *split_terminal("2", 2.0, "A", "poly")]),
        ([WHOLE_DIODE[0], *split_terminal("2", 2.0, "A", "custom")], WHOLE_DIODE),
        # The other terminal split, and the whole one a polygon pad.
        (
            WHOLE_DIODE,
            [
                *split_terminal("1", -2.0, "K", "rect"),
                Pad("2", 2.0, 0.0, 1.5, 2.0, shape="poly"),
            ],
        ),
    ],
    ids=["jlc", "kicad", "other-terminal-split"],
)
def test_a_centreless_pad_in_a_split_terminal_withholds_the_origin(kicad, jlc):
    """A split terminal sits at the anchor of its pads, a centreless one too, whichever pad pairs."""
    pins = [SymbolPin("1", "A"), SymbolPin("2", "K")]

    verdict = resolve(
        kicad, "Diode_SMD:D_SMA", "ok", "SMA_L4.3-W2.6-LS5.2-FD", jlc, pins
    )

    assert (verdict.method, verdict.rotation) == ("polarity", 180)
    assert verdict.status in APPLIED_STATUSES
    assert verdict.placement is not None
    assert verdict.placement.centreless_pairs == 1
    assert verdict.origin is None


def test_centreless_pads_are_solved_on_their_anchors():
    """Only the origin is withheld: the placement still solves on the anchors."""
    kicad = [custom("1", -1.0, 0.0), custom("2", 1.0, 0.0)]
    jlc = [Pad("1", -1.2, 0.0, 0.6, 0.6), Pad("2", 0.8, 0.0, 0.6, 0.6)]

    matched_k, matched_j, _ = pair_by_name(kicad, jlc)
    solved = align(matched_k, matched_j)

    assert solved.centreless_pairs == 2
    assert package_origin(solved) == pytest.approx((0.2, 0.0), abs=1e-9)


# ----------------------------------------------------------------------------
# The gate
# ----------------------------------------------------------------------------


def truth_file(tmp_path, body: str, header: str = TRUTH_HEADER):
    """Write a truth CSV and return its path."""
    path = tmp_path / "truth.csv"
    path.write_text(header + body, encoding="utf-8")
    return path


def sot23_rows(validator, tmp_path):
    """Return the validator's rows for one SOT-23 on the top side."""
    body = footprint_text("Q1", "F.Cu", 0)
    return validator.evaluate(board_file(tmp_path, body), validator.DEFAULT_FIXTURES)


def test_the_report_prints_the_origin_offset_from_the_pad_box_centre(tmp_path):
    """The two origin columns say how far the CPL position would move, to two decimals."""
    rows = sot23_rows(validator, tmp_path)

    table = validator.format_rows(rows)

    assert "orgdx  orgdy" in table.splitlines()[0]
    # C2132's EasyEDA drawing sits 0.099 mm right of the pad box KiCad draws.
    assert validator.origin_offset(rows[0])[0] == pytest.approx(0.099, abs=0.001)
    assert "  0.10   0.00" in table.splitlines()[1]
    # It is the offset, not the origin: a footprint whose pad box is not on its own
    # origin (a connector numbered from pin 1) shows the two apart.
    moved = dict(rows[0])
    moved["centre"] = (0.5, -0.25)
    assert validator.origin_offset(moved) == pytest.approx(
        (0.099 - 0.5, 0.25), abs=0.001
    )


def test_the_report_leaves_the_origin_columns_blank_without_a_verdict(tmp_path):
    """A part with no recorded response, and a refusal, print no origin."""
    rows = sot23_rows(validator, tmp_path)
    rows[0]["verdict"] = None

    assert validator.origin_offset(rows[0]) is None
    assert (
        validator.format_rows(rows)
        .splitlines()[1]
        .endswith("Package_TO_SOT_SMD:SOT-23")
    )


def test_truth_origins_are_optional_and_blank_means_no_origin(tmp_path):
    """A truth file without the origin columns gates no origin; an empty pair expects none."""
    without = truth_file(tmp_path, "Q1,180\n", header="reference,observed_rotation\n")
    assert validator.load_truth_origins(without) is None

    with_columns = truth_file(tmp_path, "Q1,180,0.099,0\nQ2,180,,\n")
    assert validator.load_truth_origins(with_columns) == {
        "Q1": (0.099, 0.0),
        "Q2": None,
    }


def test_a_half_filled_truth_origin_is_rejected(tmp_path):
    """One of the two numbers missing is a mistake in the file, not a blank row."""
    path = truth_file(tmp_path, "Q1,180,0.099,\n")

    with pytest.raises(SystemExit, match="non-numeric origin"):
        validator.load_truth_origins(path)


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_a_non_finite_truth_origin_is_rejected(tmp_path, value):
    """A NaN would compare as within tolerance and switch that origin check off."""
    path = truth_file(tmp_path, f"Q1,180,{value},0\n")

    with pytest.raises(SystemExit, match="non-finite origin"):
        validator.load_truth_origins(path)


def test_a_half_present_origin_header_is_rejected(tmp_path):
    """A misspelt origin column would otherwise turn every origin check off."""
    header = "reference,observed_rotation,origin_dx_mm,origin_dy\n"
    path = truth_file(tmp_path, "Q1,180,0.099,0\n", header=header)

    with pytest.raises(SystemExit, match="only origin_dx_mm is there"):
        validator.load_truth_origins(path)


@pytest.mark.parametrize(
    ("jlc", "rotation"),
    [
        ([Pad("1", 2, 0, 0.8, 0.9), Pad("2", 0, 0, 0.8, 0.9)], 0),
        ([Pad("1", 0, 2, 0.8, 0.9, 90), Pad("2", 0, 0, 0.8, 0.9, 90)], 90),
    ],
)
def test_an_axis_aligned_part_reports_the_origin_of_the_rotation_it_emits(
    jlc, rotation
):
    """JLC's pad at its origin must land on a KiCad pad at the emitted rotation, not at 180 more.

    The pairing in list order solves at 180 or 270 here; the axis rotation is folded
    under 180, and the origin must come from the pairing that gives the folded turn.
    """
    kicad = [Pad("A", -1, 0, 0.8, 0.9), Pad("B", 1, 0, 0.8, 0.9)]
    verdict = resolve(kicad, "Resistor_SMD:R_0603_1608Metric", "ok", "R0603", jlc, [])
    assert (verdict.status, verdict.method, verdict.rotation) == (
        "green",
        "axis",
        rotation,
    )
    # JLC's pad 2 is drawn at JLC's origin, so wherever the turn takes the rest of
    # the drawing, the origin itself is where that pad lands: on KiCad's pad A, the
    # other KiCad pad being where pad 1's drawing at (2, 0) or (0, 2) turns to.
    assert verdict.origin == pytest.approx((-1.0, 0.0), abs=1e-9)


@pytest.mark.parametrize(
    ("dx", "reasons"),
    [(0.099, 0), (0.103, 0), (0.12, 1)],
)
def test_a_truth_origin_is_compared_within_five_microns(tmp_path, dx, reasons):
    """Five microns of slack absorbs the drawing's rounding and nothing more."""
    rows = sot23_rows(validator, tmp_path)

    failures = validator.compare(rows, {"Q1": "180"}, {"Q1": (dx, 0.0)})

    assert len(failures) == reasons
    assert not failures or "differs from truth" in failures[0][1]


def test_a_truth_row_expecting_no_origin_fails_when_one_is_derived(tmp_path):
    """A blank pair is a claim, so a part that does derive an origin is a disagreement."""
    rows = sot23_rows(validator, tmp_path)

    failures = validator.compare(rows, {"Q1": "180"}, {"Q1": None})

    assert len(failures) == 1
    assert "expected no derived origin" in failures[0][1]


def test_a_truth_row_with_an_origin_fails_when_the_part_refuses(tmp_path):
    """A refusal carries no origin, so a filled truth row must fail rather than pass."""
    rows = sot23_rows(validator, tmp_path)
    rows[0]["verdict"] = Verdict(status="red")

    failures = validator.compare(rows, {"Q1": ""}, {"Q1": (0.099, 0.0)})

    assert len(failures) == 1
    assert "no derived origin" in failures[0][1]

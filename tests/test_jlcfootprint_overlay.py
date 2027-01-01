"""The details dialog's drawing: JLC's pads lie where the CPL puts them."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import math
from pathlib import Path
from typing import Any

import pytest

from jlcfootprint.boardfile import footprint_pads, parse_kicad_pcb
from jlcfootprint.geometry import mirror_y
from jlcfootprint.kicad_adapter import BoardPart
from jlcfootprint.overlay import (
    JLC,
    JLC_UNTURNED,
    LAYERS,
    SHOWN_AT_FIRST,
    YOURS,
    Shape,
    overlay,
)
from jlcfootprint.report import Rule
from tools.jlcfootprint.validate_board import load_pro_index, load_pro_record

from .jlcfootprint_detail_support import look_closer
from .jlcfootprint_fetch_support import alias, led, sod323, sot23, two_pads
from .jlcfootprint_support import FIXTURES, PRO_FIXTURES, recorded

SIZE = (800.0, 600.0)
BOARDS = FIXTURES.parent / "boards"


@pytest.fixture
def details(tmp_path: Path) -> Callable[..., Any]:
    """Return what the check knows of a part whose recorded data has arrived."""
    return lambda *args, **options: look_closer(tmp_path, *args, **options)


def _centre(shape: Shape) -> tuple[float, float]:
    """Return the middle of a pad."""
    across, down = shape.at[::2], shape.at[1::2]
    return (min(across) + max(across)) / 2, (min(down) + max(down)) / 2


def _in_pairs(at: tuple[float, ...]) -> list[tuple[float, float]]:
    """Return a shape's coordinates as points."""
    return list(zip(at[::2], at[1::2]))


def _pads(detail: Any, layer: str, **options: Any) -> list[Shape]:
    shapes = overlay(detail, SIZE, LAYERS, **options).shapes
    return [each for each in shapes if each.role == "pad" and each.layer == layer]


def _marks(detail: Any, role: str, layer: str) -> list[tuple[float, ...]]:
    shapes = overlay(detail, SIZE, LAYERS).shapes
    return [each.at for each in shapes if (each.role, each.layer) == (role, layer)]


def _middle_of(lines: list[tuple[float, ...]]) -> tuple[float, float]:
    """Return where lines cross in their middles."""
    x1, y1, x2, y2 = lines[0]
    return (x1 + x2) / 2, (y1 + y2) / 2


def _farthest(detail: Any) -> float:
    """Return how far the worst pad of JLC's is from the nearest of yours, in pixels."""
    yours = [_centre(pad) for pad in _pads(detail, YOURS)]
    return max(
        min(((x - a) ** 2 + (y - b) ** 2) ** 0.5 for a, b in yours)
        for x, y in map(_centre, _pads(detail, JLC))
    )


def _gate_parts(board: str) -> list[BoardPart]:
    """Return the parts of a board whose turns JLC's own preview has confirmed."""
    parts = []
    for footprint in parse_kicad_pcb(BOARDS / board / f"{board}.kicad_pcb"):
        pads = footprint_pads(footprint)
        parts.append(
            BoardPart(
                footprint.reference,
                footprint.lcsc,
                footprint.footprint_name,
                footprint.is_bottom,
                footprint.placed_rotation,
                tuple(mirror_y(pads) if footprint.is_bottom else pads),
            )
        )
    return parts


@pytest.mark.parametrize("exact_origin", [False, True])
@pytest.mark.parametrize("board", ["corner_case", "pin_functions_and_marks"])
def test_the_pads_of_every_turned_part_lie_on_each_other(
    details: Callable[..., Any], board: str, exact_origin: bool
) -> None:
    """At every turn and on both sides of the board, on the scale of the pads."""
    index = load_pro_index(PRO_FIXTURES)
    turns, sides = set(), set()
    for part in _gate_parts(board):
        record = load_pro_record(PRO_FIXTURES, index, part.lcsc)
        if record is None:
            continue
        detail = details(part, record, exact_origin=exact_origin)
        if detail.placement.turn is None:
            continue
        turns.add(detail.turn)
        sides.add(part.is_bottom)
        yours = [pad.at for pad in _pads(detail, YOURS)]
        for x, y in map(_centre, _pads(detail, JLC)):
            assert any(
                min(at[::2]) <= x <= max(at[::2])
                and min(at[1::2]) <= y <= max(at[1::2])
                for at in yours
            ), (part.reference, detail.turn)
    # The turns by 180 look the same in both directions; a quarter turn does not.
    assert turns == {0, 180, 270}
    assert sides == {False, True}


@pytest.mark.parametrize(("exact_origin", "off"), [(False, 0.0), (True, 0.099)])
def test_jlcs_pads_lie_where_the_cpl_puts_them(
    details: Callable[..., Any], exact_origin: bool, off: float
) -> None:
    """Its origin is in the middle of yours unless the parts are placed at it.

    So a part that JLC's preview shows beside its pads is beside them here too.
    """
    detail = details(sot23("Q1"), recorded("C2132"), exact_origin=exact_origin)
    pads = _pads(detail, YOURS)
    a_pad = max(pads[0].at[::2]) - min(pads[0].at[::2])
    left = min(min(pad.at[::2]) for pad in pads)
    right = max(max(pad.at[::2]) for pad in pads)
    x, _y = _middle_of(_marks(detail, "origin", JLC))
    assert (x - (left + right) / 2) / a_pad * 1.475 == pytest.approx(off, abs=0.001)


def test_a_part_the_user_turns_is_drawn_that_way(
    details: Callable[..., Any],
) -> None:
    """The pads part where the user's turn is wrong, and meet again where it is right.

    The CPL then puts JLC's origin in the middle of the pads, so it is drawn there.
    """
    part, record = sot23("Q1"), recorded("C2132")
    matched = _farthest(details(part, record))
    turned = details(part, record, turn=90)
    assert _farthest(turned) > 2 * matched
    ((x1, y1, x2, y2), _other) = _marks(turned, "origin", JLC)
    corners = [axis for pad in _pads(turned, YOURS) for axis in _in_pairs(pad.at)]
    for middle, axis in (((x1 + x2) / 2, 0), ((y1 + y2) / 2, 1)):
        values = [corner[axis] for corner in corners]
        assert middle == pytest.approx((min(values) + max(values)) / 2)
    same = details(part, record, turn=180)
    assert _farthest(same) == pytest.approx(matched)


def test_a_part_left_to_a_rule_is_drawn_as_the_rule_places_it(
    details: Callable[..., Any],
) -> None:
    """Its offset counts too, and with rules that can't be read nothing is added."""
    # EasyEDA's footprint has two pads more than the board's.
    part = sot23("Q1", lcsc="C3014306")
    record = recorded("C3014306")
    plain = details(part, record)
    assert plain.placement.turn is None
    assert [pad.at for pad in _pads(plain, JLC)] == [
        pad.at for pad in _pads(plain, JLC_UNTURNED)
    ]
    ruled = details(part, record, rule=Rule(90, (0.0, 0.0)))
    moved = details(part, record, rule=Rule(90, (4.0, 0.0)))

    def across(detail: Any) -> float:
        """Return how far right of your pins 1 JLC's origin is, in widths of a pad."""
        first = _pads(detail, YOURS)[0]
        ((x1, _y1, x2, _y2), _other) = _marks(detail, "origin", JLC)
        return ((x1 + x2) / 2 - _centre(first)[0]) / (
            max(first.at[::2]) - min(first.at[::2])
        )

    assert across(plain) == pytest.approx(0.9375 / 1.475)
    assert across(ruled) == pytest.approx(0.9375 / 1.475)
    assert across(moved) == pytest.approx((0.9375 + 4.0) / 1.475)


def test_showing_a_layer_moves_nothing(details: Callable[..., Any]) -> None:
    """The scale leaves room for what is hidden, so the eye can compare."""
    detail = details(sot23("Q1"), recorded("C2132"))
    everything = overlay(detail, SIZE, LAYERS).shapes
    for layers in ((), (YOURS,), (YOURS, JLC)):
        some = overlay(detail, SIZE, layers).shapes
        assert some == [
            each for each in everything if each.layer in layers or each.role == "grid"
        ]
    for shape in everything:
        if shape.role == "pad":
            assert all(0 < x < SIZE[0] for x in shape.at[::2])
            assert all(0 < y < SIZE[1] for y in shape.at[1::2])


def test_the_marks_tell_the_two_ends_of_a_part_apart(
    details: Callable[..., Any],
) -> None:
    """A dot and a ring for pin 1, a plus above your pad and one below JLC's."""
    lying = details(sot23("Q1"), recorded("C2132"), exact_origin=True)
    ((x, y, dot),) = _marks(lying, "pin1", YOURS)
    ((ring_x, ring_y, ring),) = _marks(lying, "pin1", JLC)
    assert (ring_x, ring_y) == pytest.approx((x, y), abs=50)
    assert dot < ring
    assert _marks(lying, "plus", YOURS) == [], "only a part with two ends has one"

    # KiCad numbers an LED's cathode 1 and JLC this part's anode.
    detail = details(led("D1"), recorded("C2286"))
    ((x, y, _dot),) = _marks(detail, "pin1", YOURS)
    ((ring_x, _ring_y, _ring),) = _marks(detail, "pin1", JLC)
    assert abs(ring_x - x) > 100
    for layer, pad, side in ((YOURS, x, -1), (JLC, ring_x, 1)):
        arms = _marks(detail, "plus", layer)
        assert len(arms) == 2
        at_x, at_y = _middle_of(arms)
        # JLC's pin 1 is the anode, and your pin 2.
        assert (at_x == pytest.approx(pad, abs=1)) is (layer == JLC)
        assert (at_y - y) * side > 0, "yours above the pad, JLC's below it"
    legend = overlay(detail, SIZE).legend
    assert "Positive pad: yours + above it, JLC's + below it." in legend


def test_both_origins_show_where_they_meet(details: Callable[..., Any]) -> None:
    """KiCad's is the thin one on top; JLC's lies 0.1 mm beside it on this SOT-23."""
    detail = details(sot23("Q1"), recorded("C2132"), exact_origin=True)
    shapes = overlay(detail, SIZE).shapes
    layers = [each.layer for each in shapes if each.role == "origin"]
    assert layers == [JLC, JLC, YOURS, YOURS]
    widths = {each.layer: each.width for each in shapes if each.role == "origin"}
    assert widths[JLC] > widths[YOURS] + 2
    yours, theirs = (
        _middle_of(_marks(detail, "origin", layer)) for layer in (YOURS, JLC)
    )
    assert theirs[1] == pytest.approx(yours[1])
    assert 5 < theirs[0] - yours[0] < 25
    # Without JLC's data there is yours alone.
    unknown = overlay(details(sot23("Q1")), SIZE).shapes
    assert {each.layer for each in unknown if each.role == "origin"} == {YOURS}


@pytest.mark.parametrize("far", [0.0, 12.0])
def test_an_origin_on_pin_1_or_far_from_the_pads_is_seen(
    details: Callable[..., Any], far: float
) -> None:
    """KiCad's connectors have theirs on pin 1, and a footprint can have it anywhere."""
    part = two_pads("J1", "C1", "Lib:Header", 2.54, (1.7, 1.7))
    first = part.pads[0]
    moved = tuple(
        pad._replace(x=pad.x - first.x + far, y=pad.y - first.y) for pad in part.pads
    )
    detail = details(replace(part, pads=moved))
    arms = _marks(detail, "origin", YOURS)
    assert all(0 < x < SIZE[0] for arm in arms for x in arm[::2])
    ((x, _y, dot),) = _marks(detail, "pin1", YOURS)
    if not far:
        assert _middle_of(arms)[0] == pytest.approx(x)
        ((x1, y1, x2, y2), _other) = arms
        assert ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5 / 2 > dot + 2


def test_jlcs_plus_is_left_out_where_its_drawings_disagree(
    details: Callable[..., Any],
) -> None:
    """The turn follows from more than the marks; one of them would look reversed."""
    detail = details(led("D1"), recorded("C2286"))
    marks = detail.comparison.marks
    marked = replace(marks, positive_pad="1", positive_pin="2")
    detail = replace(detail, comparison=detail.comparison._replace(marks=marked))
    assert _marks(detail, "plus", JLC) == []
    assert "Positive pad: yours + above it." in overlay(detail, SIZE).legend


def test_a_pad_of_a_free_shape_is_only_a_box(details: Callable[..., Any]) -> None:
    """Its stored place need not be the middle of its copper, so the legend warns."""
    part = sot23("Q1")
    free = tuple(pad._replace(shape="custom") for pad in part.pads)
    assert "free shape" not in overlay(details(part), SIZE).legend
    detail = details(replace(part, pads=free), recorded("C2132"))
    legend = overlay(detail, SIZE).legend
    assert "A pad of a free shape is drawn as a box, which can lie off its copper." in (
        legend
    )


@pytest.mark.parametrize(
    ("functions", "side"),
    [
        (("K", "A"), "right"),
        (("A", "C"), "left"),
        (("+", "-"), "left"),
        (("A", "B"), ""),
        (("A1", "A2"), ""),
        (("A", ""), ""),
    ],
)
def test_a_plus_needs_two_ends_that_differ(
    details: Callable[..., Any], functions: Any, side: str
) -> None:
    """A switch has an A as well, and a diode that works both ways has two."""
    part = two_pads("X1", "C1", "Lib:Two", 1.0, (0.5, 0.5), functions)
    marks = _marks(details(part), "plus", YOURS)
    assert len(marks) == (2 if side else 0)
    for left, _top, right, _bottom in marks:
        assert ("right" if left + right > SIZE[0] else "left") == side


def test_a_pad_of_any_angle_keeps_its_shape(details: Callable[..., Any]) -> None:
    """A pad turned 45 degrees leans the same way on both sides of the board."""
    part = two_pads("R1", "C1", "Lib:Leaning", 2.0, (2.0, 0.5))
    pads = tuple(pad._replace(rotation=45.0) for pad in part.pads)
    top = _pads(details(replace(part, pads=pads)), YOURS)
    # A mirrored footprint's pads turn the other way.
    pads = tuple(pad._replace(rotation=-45.0) for pad in part.pads)
    bottom = _pads(details(replace(part, pads=pads, is_bottom=True)), YOURS)
    assert [pad.at for pad in top] == [pytest.approx(pad.at) for pad in bottom]
    (x1, y1), (x2, y2), _, _ = _in_pairs(top[0].at)
    assert x2 - x1 == pytest.approx(y1 - y2), "the long side rises to the right"


@pytest.mark.parametrize("shape", ["circle", "oval", "OVAL"])
@pytest.mark.parametrize("size", [(1.0, 1.0), (2.0, 1.0), (1.0, 2.0)])
def test_a_round_pad_is_drawn_without_corners(
    details: Callable[..., Any], shape: str, size: tuple[float, float]
) -> None:
    """Or two pads would seem to meet by corners that neither has."""
    part = two_pads("R1", "C1", "Lib:Round", 3.0, size)
    square = _pads(details(part), YOURS)[0]
    pads = tuple(pad._replace(shape=shape) for pad in part.pads)
    drawn = _pads(details(replace(part, pads=pads)), YOURS)[0]
    assert _centre(drawn) == pytest.approx(_centre(square))
    half = [max(square.at[axis::2]) - _centre(square)[axis] for axis in (0, 1)]
    radius = min(half)
    for point in _in_pairs(drawn.at):
        # Each point is a radius away from the line between the middles of the ends.
        off = [
            max(abs(at - middle) - (reach - radius), 0.0)
            for at, middle, reach in zip(point, _centre(square), half)
        ]
        assert math.hypot(*off) == pytest.approx(radius)
    for axis in (0, 1):
        assert max(drawn.at[axis::2]) == pytest.approx(max(square.at[axis::2]))


@pytest.mark.parametrize("size", [(1.0, 1.0), (2.0, 1.0), (1.0, 2.0)])
def test_an_ellipse_is_drawn_as_one(
    details: Callable[..., Any], size: tuple[float, float]
) -> None:
    """It has less copper than an oval of its size."""
    part = two_pads("R1", "C1", "Lib:Round", 3.0, size)
    square = _pads(details(part), YOURS)[0]
    pads = tuple(pad._replace(shape="ELLIPSE") for pad in part.pads)
    drawn = _pads(details(replace(part, pads=pads)), YOURS)[0]
    half = [max(square.at[axis::2]) - _centre(square)[axis] for axis in (0, 1)]
    for point in _in_pairs(drawn.at):
        across, along = (
            (at - middle) / reach
            for at, middle, reach in zip(point, _centre(square), half)
        )
        assert math.hypot(across, along) == pytest.approx(1)


@pytest.mark.parametrize("known", [True, False])
def test_the_legend_explains_what_is_drawn(
    details: Callable[..., Any], known: bool
) -> None:
    """It names the marks that are there, and says when JLC's pads are not known."""
    detail = details(sod323("D1", "KA"), recorded("C7502694") if known else None)
    legend = overlay(detail, SIZE).legend
    assert legend == (
        "Grid: 1 mm. Pin 1: yours a dot, JLC's a magenta ring. "
        "Positive pad: yours + above it. Origin: yours a thin ×, JLC's a blue ×."
        if known
        else "Grid: 1 mm. Pin 1: yours a dot. Positive pad: yours + above it. "
        "Origin: yours a thin ×. JLC's pads are not known."
    )
    assert "Pin 1" not in overlay(detail, SIZE, ()).legend


def test_the_legend_tells_unreadable_pads_from_unknown_ones(
    details: Callable[..., Any],
) -> None:
    """Pads that are not known may still come."""
    unread = replace(recorded("C2132"), pads=[], skipped_pads=3)
    legend = overlay(details(sot23("Q1"), unread), SIZE).legend
    assert legend.endswith(" JLC's pads can't be read.")


def test_the_marks_and_their_lines_grow_with_the_density(
    details: Callable[..., Any],
) -> None:
    """On a screen of double density they would be half as large otherwise."""
    detail = details(led("D1"), recorded("C2286"))
    once, twice = (
        {
            (each.role, each.layer): (
                each.at[2] if each.kind == "circle" else math.dist(*_in_pairs(each.at)),
                each.width,
            )
            for each in overlay(detail, SIZE, SHOWN_AT_FIRST, density).shapes
            if each.role in ("pin1", "plus", "origin")
        }
        for density in (1.0, 2.0)
    )
    assert set(once) == {
        (role, layer) for role in ("pin1", "plus", "origin") for layer in (YOURS, JLC)
    }
    for mark, (size, width) in once.items():
        # Your pin 1 is a filled dot, whose line is not seen.
        grown = width if mark == ("pin1", YOURS) else 2 * width
        assert twice[mark] == pytest.approx((2 * size, grown)), mark


def test_an_origin_outside_the_pads_is_in_the_drawing(
    details: Callable[..., Any],
) -> None:
    """Both KiCad's connectors and JLC's packages can have theirs beside the pads."""
    part = sot23("Q1")
    aside = replace(part, pads=tuple(pad._replace(x=pad.x + 9) for pad in part.pads))
    detail = details(part, recorded("C2132"), turn=0)
    pads = [pad._replace(x=pad.x + 9) for pad in detail.comparison.pads]
    theirs = replace(
        detail, middle=(-9.0, 0.0), comparison=detail.comparison._replace(pads=pads)
    )
    for each, layer in ((theirs, JLC), (details(aside), YOURS)):
        x, y = _middle_of(_marks(each, "origin", layer))
        assert 0 < x < SIZE[0]
        assert 0 < y < SIZE[1]


@pytest.mark.parametrize("size", [(1.0, 1.0), (30.0, 900.0), (4000.0, 3000.0)])
def test_it_draws_on_a_canvas_of_any_size(
    details: Callable[..., Any], size: tuple[float, float]
) -> None:
    """A footprint without a pad, or with one that has no size, is drawn as well."""
    bare = BoardPart("X1", "C1", "Lib:Bare", False, 0.0, ())
    flat = two_pads("X2", "C1", "Lib:Flat", 0.0, (0.0, 0.0))
    for part in (bare, flat, sot23("Q1")):
        shapes = overlay(details(part, alias(part.lcsc)), size).shapes
        grid = [each for each in shapes if each.role == "grid"]
        assert 2 <= len(grid) < 200


def test_a_pad_without_a_place_is_left_out(details: Callable[..., Any]) -> None:
    """The check gives such a part no turn, and its details still open to say so."""
    record = recorded("C2132")
    first, *others = record.pads
    broken = replace(record, pads=[{**first, "x": float("inf")}, *others])
    detail = details(sot23("Q1"), broken)
    assert detail.turn == 0
    assert len(_pads(detail, JLC)) == 2


def test_a_rule_that_moves_a_part_off_the_board_leaves_the_grid_out(
    details: Callable[..., Any],
) -> None:
    """Such as one in nanometres: its lines would be too many to draw."""
    rule = Rule(0, (1_500_000.0, 0.0))
    wide = two_pads("R1", "C25804", "Lib:Wide", 5.0, (0.8, 0.95))
    drawing = overlay(details(wide, recorded("C25804"), rule=rule), SIZE)
    assert len(drawing.shapes) < 50
    assert "Grid" not in drawing.legend

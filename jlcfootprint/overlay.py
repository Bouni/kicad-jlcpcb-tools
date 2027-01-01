"""The drawing of the details dialog: your pads and JLC's over each other.

``overlay`` works out every shape in the pixels of the canvas, so the dialog only
gives them colours.

Everything is drawn in the frame of the KiCad footprint, in mm with Y down, so a part
on the bottom is seen from there.  JLC's pads are turned as the CPL turns the part, and
they lie where it puts them: JLC's origin is in the middle of your pads, moved by the
correction rule that places the part, or where the comparison found it when the parts are
placed at JLC's package origin.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
import math
from typing import NamedTuple, Optional

from .detail import KICAD_ORIGIN, PartDetail, Point
from .fit import centreless
from .geometry import Pad, pad_geom, rotate
from .kicad_adapter import BoardPart
from .polarity import function_terminals, terminal_of

# What can be shown.
YOURS = "yours"
JLC = "jlc"
JLC_UNTURNED = "jlc_unturned"
LAYERS = (YOURS, JLC, JLC_UNTURNED)
SHOWN_AT_FIRST = (YOURS, JLC)

# The pads with round ends, as KiCad and EasyEDA name them.
ROUND_SHAPES = frozenset({"circle", "oval", "ellipse"})
ROUNDING = 8  # the straight lines that a quarter of a circle is drawn with

MARGIN = 0.15  # around all the pads, as a part of their size
GRIDS_MM = (0.5, 1.0, 2.0, 5.0, 10.0, 20.0)
MOST_LINES = 200  # on the canvas's longer side; a denser grid is left out
# The marks keep these sizes at any scale, in pixels of a screen of normal density.
DOT = 5.0
RING = 8.0
RING_WIDTH = 2.0
ARM = 4.0  # of a plus
GAP = 5.0  # between a pad and its plus
# The arms reach out of the dot, for many of KiCad's connectors have their origin on
# pin 1.  JLC's origin is the wider one and lies below, so both show where they meet.
ORIGIN_ARM = 8.0
JLC_ORIGIN_WIDTH = 4.0


class Shape(NamedTuple):
    """One shape on the canvas.

    ``at`` is the points around a ``pad``, the centre and the radius of a
    ``circle``, or both ends of a ``line``: x and y by turns.  ``role`` says what it
    stands for: ``pad``, ``grid``, ``pin1``, ``plus`` or ``origin``.  ``width`` is that
    of its lines.
    """

    kind: str
    role: str
    layer: str
    at: tuple[float, ...]
    width: float = 1.0


class Overlay(NamedTuple):
    """The shapes to draw, in their order, and what explains them."""

    shapes: list[Shape]
    legend: str


def _turned(pads: Iterable[Pad], turn: int, origin: Point) -> list[Pad]:
    """Return the pads turned counter-clockwise, their origin put at ``origin``."""
    turned = []
    for pad in pads:
        x, y = rotate(pad.x, pad.y, -turn)
        turned.append(
            pad._replace(x=x + origin[0], y=y + origin[1], rotation=pad.rotation + turn)
        )
    return turned


def _outline(pad: Pad) -> list[Point]:
    """Return the points around a pad, turned as it is: its corners unless it is round."""
    right, down = pad.width / 2, pad.height / 2
    shape = pad.shape.lower()
    is_round = shape in ROUND_SHAPES
    # How far the rounding of each corner reaches: an oval has half circles for ends.
    wide = tall = min(right, down) if is_round else 0.0
    if shape == "ellipse":
        wide, tall = right, down
    points = []
    for quarter, (across, along) in enumerate(((-1, -1), (1, -1), (1, 1), (-1, 1)), 2):
        for step in range(ROUNDING + 1 if is_round else 1):
            angle = math.radians(90 * (quarter + step / ROUNDING))
            x, y = rotate(
                across * (right - wide) + wide * math.cos(angle),
                along * (down - tall) + tall * math.sin(angle),
                -pad.rotation,
            )
            points.append((pad.x + x, pad.y + y))
    return points


def _around(points: Collection[Point]) -> tuple[Point, Point]:
    """Return the centre of all the points, and their extent with the margin."""

    left, top = (min(axis) for axis in zip(*points))
    right, bottom = (max(axis) for axis in zip(*points))
    widened = 1 + 2 * MARGIN
    return (
        ((left + right) / 2, (top + bottom) / 2),
        # A footprint without an extent would scale without end.
        (max(right - left, 0.1) * widened, max(bottom - top, 0.1) * widened),
    )


def overlay(
    detail: PartDetail,
    size: Point,
    layers: Collection[str] = SHOWN_AT_FIRST,
    density: float = 1.0,
) -> Overlay:
    """Return the drawing for a canvas of ``size`` pixels, with ``layers`` of the pads.

    The scale leaves room for every layer, shown or not, so the drawing stays where
    it is when one is switched.  ``density`` is the pixels per pixel of a normal
    screen.
    """
    origin = detail.origin
    theirs = detail.comparison.pads
    pads = {
        JLC_UNTURNED: _turned(theirs, 0, origin),
        JLC: _turned(theirs, detail.turn, origin),
        YOURS: _yours(detail.part),
    }
    origins = {YOURS: KICAD_ORIGIN}
    if theirs:
        origins[JLC] = origin
    points = [
        point for each in pads.values() for pad in each for point in _outline(pad)
    ]
    middle, extent = _around([*points, *origins.values()])
    scale = min(size[0] / extent[0], size[1] / extent[1])

    def at(x: float, y: float) -> Point:
        return (
            size[0] / 2 + (x - middle[0]) * scale,
            size[1] / 2 + (y - middle[1]) * scale,
        )

    pitch = min(GRIDS_MM, key=lambda length: abs(length * scale - size[0] / 4))
    step = pitch * scale
    shapes = _grid(size, step) if max(size) <= MOST_LINES * step else []
    shown = {layer: each for layer, each in pads.items() if layer in layers}
    for layer, each in shown.items():
        for pad in each:
            points = [axis for point in _outline(pad) for axis in at(*point)]
            shapes.append(Shape("pad", "pad", layer, tuple(points)))
    positive = {
        YOURS: _your_positive(detail),
        JLC: _jlc_positive(detail),
        JLC_UNTURNED: _jlc_positive(detail),
    }
    for layer, each in shown.items():
        mine = layer == YOURS
        for pad in each:
            x, y = at(pad.x, pad.y)
            if pad.number == "1":
                radius = (DOT if mine else RING) * density
                width = 1.0 if mine else RING_WIDTH * density
                shapes.append(Shape("circle", "pin1", layer, (x, y, radius), width))
            if pad.number == positive[layer]:
                # Yours above the pad and JLC's below it, so that both are seen
                # where the two pads lie on each other.
                away = pad_geom(pad)[3] * scale / 2 + (GAP + ARM) * density
                y = y - away if mine else y + away
                shapes.extend(_cross("plus", layer, (x, y), ARM * density, 0, density))
    for layer, width in ((JLC, JLC_ORIGIN_WIDTH), (YOURS, 1.0)):
        if layer in shown and layer in origins:
            place, arm = at(*origins[layer]), ORIGIN_ARM * density
            shapes.extend(_cross("origin", layer, place, arm, 45, width * density))
    boxed = any(centreless(pad) for each in shown.values() for pad in each)
    return Overlay(shapes, _legend(detail, shapes, pitch, boxed))


def _grid(size: Point, step: float) -> list[Shape]:
    """Return the lines of a grid through the middle of the canvas."""
    width, height = size
    shapes = []
    for index in range(-int(width / 2 / step), int(width / 2 / step) + 1):
        x = width / 2 + index * step
        shapes.append(Shape("line", "grid", "", (x, 0.0, x, height)))
    for index in range(-int(height / 2 / step), int(height / 2 / step) + 1):
        y = height / 2 + index * step
        shapes.append(Shape("line", "grid", "", (0.0, y, width, y)))
    return shapes


def _cross(
    role: str, layer: str, at: Point, arm: float, angle: int, width: float = 1.0
) -> list[Shape]:
    """Return two lines that cross at a point, a plus at 0 degrees and an x at 45."""
    shapes = []
    for direction in (angle, angle + 90):
        x = arm * math.cos(math.radians(direction))
        y = arm * math.sin(math.radians(direction))
        ends = (at[0] - x, at[1] - y, at[0] + x, at[1] + y)
        shapes.append(Shape("line", role, layer, ends, width))
    return shapes


def _yours(part: BoardPart) -> list[Pad]:
    """Return the board's pads.  Those of a mirrored footprint keep their turn unmirrored."""
    if not part.is_bottom:
        return list(part.pads)
    return [pad._replace(rotation=-pad.rotation) for pad in part.pads]


def _is_two_pad(pads: Iterable[Pad]) -> bool:
    """Return whether the pads have two numbers.  On others a plus is an input's name."""
    return len({pad.number for pad in pads if pad.number}) == 2


def _your_positive(detail: PartDetail) -> Optional[str]:
    """Return the number of the pad that the schematic makes the positive one."""
    pads = detail.part.pads
    # One name for both ends (a two-way diode's A1 and A2) says nothing of either.
    if not _is_two_pad(pads) or len(function_terminals(list(pads), diode=True)) != 2:
        return None
    return next(
        (pad.number for pad in pads if terminal_of(pad) in ("anode", "positive")), None
    )


def _jlc_positive(detail: PartDetail) -> Optional[str]:
    """Return the number of the pad that JLC's drawings mark as the positive one.

    None where the footprint and the symbol disagree: the turn follows from more than
    these marks, and one of them would make a part that is right look reversed.
    """
    marks = detail.comparison.marks
    if marks is None or not _is_two_pad(detail.comparison.pads):
        return None
    marked = {number for number in (marks.positive_pad, marks.positive_pin) if number}
    return marked.pop() if len(marked) == 1 else None


def _legend(
    detail: PartDetail, shapes: Iterable[Shape], pitch: float, boxed: bool
) -> str:
    """Explain the marks that are drawn. ``boxed`` pads have another shape than drawn.

    The marks fill a line of the smallest dialog, so what else there is to say has its
    own.
    """
    drawn = {(shape.role, shape.layer) for shape in shapes}
    theirs = {role for role, layer in drawn if layer in (JLC, JLC_UNTURNED)}
    said = [f"Grid: {pitch:g} mm."] if ("grid", "") in drawn else []
    for role, subject, your_mark, jlc_mark in (
        ("pin1", "Pin 1", "a dot", "a magenta ring"),
        ("plus", "Positive pad", "+ above it", "+ below it"),
        ("origin", "Origin", "a thin ×", "a blue ×"),
    ):
        marks = [f"yours {your_mark}"] if (role, YOURS) in drawn else []
        if role in theirs:
            marks.append(f"JLC's {jlc_mark}")
        if marks:
            said.append(f"{subject}: {', '.join(marks)}.")
    if not detail.comparison.pads:
        record = detail.comparison.record
        unread = record is not None and record.skipped_pads
        said.append(
            "JLC's pads can't be read." if unread else "JLC's pads are not known."
        )
    line = " ".join(said)
    if boxed:
        line += (
            "\nA pad of a free shape is drawn as a box, which can lie off its copper."
        )
    return line

"""Everything known of one part's check, and the facts the details dialog lists."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
import time
from typing import Optional

from .controller import Comparison
from .fit import package_origin
from .geometry import Pad, named_pads, pad_box_centre, pad_pitch
from .kicad_adapter import BoardPart
from .presentation import explanation, sentence
from .report import CplPlacement, some_of
from .verdicts import FAILED, PENDING

# Pads and origins closer than this (mm) read as being in the same place.
SAME_PLACE_MM = 0.005

Facts = list[tuple[str, str]]
Point = tuple[float, float]

# KiCad places a footprint by this point of its frame, wherever its pads are.
KICAD_ORIGIN: Point = (0.0, 0.0)


@dataclass(frozen=True)
class PartDetail:
    """One part as the CPL places it, with what that is worked out from."""

    part: BoardPart
    placement: CplPlacement
    kicad_angle: float  # the part's angle in the CPL before anything is added
    middle: Point  # of the pads, as the CPL takes it, in the footprint's frame (mm)
    is_placed: bool  # whether the CPL has the part at all
    sharing: tuple[BoardPart, ...]  # the board's parts that the user's own turn covers
    rules_known: bool  # False while the correction rules can't be read
    comparison: Comparison

    @property
    def turn(self) -> int:
        """Return what the CPL adds to KiCad's angle, 0 while the rules can't be read."""
        if self.placement.turn is not None:
            return self.placement.turn
        return 0 if self.placement.rule is None else self.placement.rule.turn

    @property
    def is_aligned(self) -> bool:
        """Return whether the CPL turns the part as the comparison does."""
        solved = self.comparison.solved
        return (
            self.placement.turn is not None
            and solved is not None
            and solved.placement is not None
            and solved.rotation == self.placement.turn
        )

    @property
    def origin(self) -> Point:
        """Return where JLC's origin is drawn, in the footprint's frame (mm)."""
        if self.is_aligned:
            return package_origin(self.comparison.solved.placement)
        x, y = self.middle
        if self.placement.turn is None and self.placement.rule is not None:
            right, down = self.placement.rule.offset
            return x + right, y + down
        return x, y

    @property
    def is_origin_sure(self) -> bool:
        """Return False where the pads lie on each other by a pad without a known middle."""
        return not self.is_aligned or self.comparison.solved.origin is not None


def title(detail: PartDetail) -> str:
    """Return the dialog's title."""
    return f"{detail.part.reference} · {detail.part.lcsc}"


def summary(detail: PartDetail) -> list[str]:
    """Say how the part is placed and why, with every remark the check has on it."""
    lines = explanation(detail.placement, detail.rules_known)
    verdict = detail.placement.verdict
    if verdict is not None and verdict.notes:
        remark = sentence(verdict.notes)
        if not any(verdict.notes in line or remark in line for line in lines):
            lines.append(remark)
    if detail.rules_known or detail.placement.turn is not None:
        lines.append(_in_the_cpl(detail))
    return lines


def _in_the_cpl(detail: PartDetail) -> str:
    """Say which angle and which place the CPL gives the part."""
    if not detail.is_placed:
        return (
            "It is not in the CPL: the board marks it DNP or keeps it out of "
            "position files."
        )
    angle = (detail.kicad_angle + detail.turn) % 360
    kicad = f"KiCad's {detail.kicad_angle:g}°"
    if detail.part.is_bottom:
        # The CPL counts the angle the other way round there.
        kicad = f"180° - KiCad's {(180 - detail.kicad_angle) % 360:g}°"
    added = f" + {detail.turn}°" if detail.turn else ""
    placement = detail.placement
    place = "at JLC's origin" if placement.at_origin else "by the middle of your pads"
    if placement.turn is None and placement.rule is not None:
        place += placement.rule.shift
    return f"In the CPL: {angle:g}° ({kicad}{added}), placed {place}."


def scope(detail: PartDetail) -> str:
    """Say which parts the user's own turn covers."""
    part = detail.part
    names = dict.fromkeys(
        other.reference for other in detail.sharing if other.key != part.key
    )
    # A panel's copies share the reference as well.
    others = [f"the other {name}" if name == part.reference else name for name in names]
    if not others:
        return "It is kept in this project."
    return (
        f"It is kept in this project, and turns {some_of(others)} too: "
        "the same part number on the same pads."
    )


def parse_turn(text: str) -> Optional[int]:
    """Return the turn a user typed, from 0 to 359, or None if it is not one."""
    try:
        turn = int(text.strip().rstrip("°"))
    except ValueError:
        return None
    # More than a full turn is a slip of the finger.
    return turn % 360 if abs(turn) <= 360 else None


# The facts


def your_facts(detail: PartDetail) -> Facts:
    """Return what the board says of the part's footprint."""
    part = detail.part
    functions = {
        pad.number: pad.pin_function
        for pad in named_pads(list(part.pads))
        if pad.pin_function
    }
    return [
        ("Footprint", part.footprint_name),
        *_pad_facts(part.pads),
        ("Pins", _pins(functions.items())),
        ("Origin", _from_the_middle(part, KICAD_ORIGIN)),
        ("Side", "bottom, drawn as seen from there" if part.is_bottom else "top"),
        ("Courtyard", _box_size(part.courtyard)),
    ]


def jlc_facts(detail: PartDetail) -> Facts:
    """Return what EasyEDA says of the part's footprint and symbol."""
    known = detail.comparison
    record = known.record
    if known.problem:
        return [("Footprint", f"the stored data can't be read: {known.problem}")]
    if record is None:
        return [("Footprint", "not known yet")]
    fetched = ("Fetched", _when(known.fetched_at))
    if not record.puuid:
        return [("Footprint", record.package_name or "EasyEDA has none"), fetched]
    named = ("Footprint", record.package_name or "unnamed")
    unread = f"{record.skipped_pads} that can't be read" if record.skipped_pads else ""
    if not known.pads:
        return [named, ("Pads", unread or "not known")]
    (_, pads), pitch = _pad_facts(known.pads)
    return [
        named,
        ("Pads", f"{pads}, and {unread}" if unread else pads),
        pitch,
        ("Pins", _pins((pin.number, pin.label) for pin in record.symbol_pins)),
        ("Marked +", _marked(known)),
        (
            "Origin",
            _from_the_middle(detail.part, detail.origin)
            if detail.is_origin_sure
            else "not known",
        ),
        ("EasyEDA ID", record.puuid),
        fetched,
    ]


def comparison_facts(detail: PartDetail) -> Facts:
    """Return how the two footprints compare, nothing for a part not compared."""
    verdict = detail.placement.verdict
    if verdict is None or verdict.status in (PENDING, FAILED):
        return []
    facts = []
    if verdict.rotation is not None:
        facts.append(
            ("Turn", f"{verdict.rotation}° by {_BASES[verdict.method or 'none']}")
        )
        facts.append(("Confidence", verdict.confidence or "none"))
    if verdict.name_rotation is not None:
        facts.append(("Turn by JLC's name", f"{verdict.name_rotation}°"))
    solved = detail.comparison.solved
    if solved is not None and solved.polarity_source:
        source = solved.polarity_source
        facts.append(("Polarity from", _POLARITY_SOURCES.get(source, source)))
    # Pads that all miss overlap by 0 %, as those of a part that was not measured.
    if verdict.overlap_mean or verdict.fit == "pitch":
        facts.append(
            (
                "Overlap",
                f"{verdict.overlap_mean or 0:.0%} on average, "
                f"{verdict.overlap_min or 0:.0%} at worst",
            )
        )
        facts.append(("Pads apart", f"{verdict.residual_mm or 0:.2f} mm RMS"))
    if verdict.body_excess_mm is not None:
        facts.append(
            ("JLC's body", f"{verdict.body_excess_mm:g} mm over your courtyard")
        )
    return facts


# What a verdict's rotation was found by (``Verdict.method``).
_BASES = {
    "geometry": "the pads' positions",
    "polarity": "polarity",
    "shape": "the pads' shapes",
    "number": "the pad numbers",
    "function": "the pin functions",
    "axis": "the pads' axis",
    "none": "nothing",
}
# Where JLC's polarity was read (``Verdict.polarity_source``).
_POLARITY_SOURCES = {
    "token": "JLC's footprint name",
    "label": "the symbol's pin names",
    "drawing": "the + marks in the drawings",
}


def _pad_facts(pads: Sequence[Pad]) -> Facts:
    """Return how many pads there are and how far apart the nearest two are."""
    named = named_pads(list(pads))
    numbers = len({pad.number for pad in named})
    shared = f", with {numbers} numbers" if numbers != len(pads) else ""
    pitch = pad_pitch(named)
    return [
        ("Pads", f"{len(pads)}{shared}"),
        ("Pitch", "none" if pitch is None else f"{pitch:.2f} mm"),
    ]


def _pins(pins: Iterable[tuple[str, str]]) -> str:
    """Return the pins that have a name, by number."""
    named = sorted((len(number), number, name) for number, name in pins if name)
    return ", ".join(f"{number} = {name}" for _, number, name in named) or "unnamed"


def _marked(known: Comparison) -> str:
    """Say which of the drawings mark a positive terminal."""
    marks = known.marks
    found = []
    if marks is not None and marks.positive_pad:
        found.append(f"pad {marks.positive_pad} in the footprint")
    if marks is not None and marks.positive_pin:
        found.append(f"pin {marks.positive_pin} in the symbol")
    return ", ".join(found) or "nothing"


def _from_the_middle(part: BoardPart, origin: Point) -> str:
    """Say where an origin lies on your footprint, as the drawing shows it.

    That is the footprint's own middle, whatever the part's angle on the board, where
    the CPL takes the middle of the box around the pads of the turned part.
    """
    centre = pad_box_centre(list(part.pads))
    if centre is None:
        return "your footprint has no pads"
    right, down = (at - middle for at, middle in zip(origin, centre))
    moved = []
    if abs(right) >= SAME_PLACE_MM:
        moved.append(f"{abs(right):.2f} mm {'right' if right > 0 else 'left'}")
    if abs(down) >= SAME_PLACE_MM:
        moved.append(f"{abs(down):.2f} mm {'down' if down > 0 else 'up'}")
    if not moved:
        return "the middle of your pads"
    return f"{', '.join(moved)} from the middle of your pads"


def _box_size(box: Optional[tuple[float, float, float, float]]) -> str:
    """Return a box's width by its height."""
    if box is None:
        return "none"
    left, top, right, bottom = box
    return f"{right - left:.2f} x {bottom - top:.2f} mm"


def _when(stamp: int) -> str:
    """Return a time as the user's clock shows it."""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(stamp))

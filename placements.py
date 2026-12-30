"""Work out where each footprint goes in the placement file (CPL), from board records.

Plain functions over ``kicad_backend`` records, with no wx and no KiCad
objects. The board's lengths are KiCad's integer nanometres, its Y pointing
down; the file's are millimetres from the drill and place file origin, its Y
pointing up.
"""

import logging
import math
from typing import Any, Optional

from .board_parts import library_item_name, value_text
from .correction_data import CorrectionMatch
from .kicad_backend.records import BoardSnapshot, ComponentRecord

_LOGGER = logging.getLogger(__name__)
_NM_PER_MM = 1_000_000


def placement_centre(component: ComponentRecord) -> tuple[int, int]:
    """Return the middle of the box around a footprint's soldered pads.

    A soldered pad is on copper and is not a bare hole, so neither a mounting
    hole nor a paste-only aperture moves the part. A footprint with no
    soldered pad is placed by its anchor.
    """
    boxes = [
        pad.bbox_nm for pad in component.pads if pad.kind != "npth" and pad.on_copper
    ]
    if not boxes:
        return component.position_nm
    lefts, tops, rights, bottoms = zip(*boxes)
    left, top = min(lefts), min(tops)
    return left + (max(rights) - left) // 2, top + (max(bottoms) - top) // 2


def placement_angle(component: ComponentRecord) -> float:
    """Return a footprint's angle before any correction, a bottom one's mirrored."""
    if component.side == "bottom":
        return (180 - component.orientation_deg) % 360
    return component.orientation_deg


def component_placement(component: ComponentRecord) -> tuple[Any, ...]:
    """Return what one footprint's placement is worked out from."""
    return (
        component.reference,
        library_item_name(component.footprint_lib_id),
        component.side,
        placement_angle(component),
        placement_centre(component),
        component.position_nm,
    )


def placement_facts(board: BoardSnapshot) -> tuple[Any, ...]:
    """Return what every placement is worked out from, to tell two reads apart.

    Each comes with its footprint's key, because copies that share a reference
    can have corrections of their own.
    """
    return board.aux_origin_nm, sorted(
        (component.key, component_placement(component))
        for component in board.components
    )


def footprint_facts(board: BoardSnapshot) -> dict[str, tuple[Any, ...]]:
    """Return what the check turns and places each footprint by, to tell two reads apart.

    Pads can trade their pin functions or change their size without moving the
    footprint, and the part then takes another turn to match JLC's. All of it is
    kept by the footprint's key: a panel's copies share a reference, and what
    one of them has must not pass for the other's.
    """
    return {
        component.key: (
            component_placement(component),
            component.pads,
            component.courtyard,
        )
        for component in board.components
    }


def _coordinate(value: float) -> int:
    """Return whole nanometres, refusing what KiCad's 32-bit coordinates can't hold."""
    whole = int(value)
    if not -(2**31) <= whole <= 2**31 - 1:
        raise ValueError("position exceeds KiCad's signed 32-bit coordinate range")
    return whole


def _described(component: ComponentRecord) -> tuple[str, str, str, str]:
    """Return a footprint's reference, value, name and side, as the log gives them."""
    return (
        component.reference,
        value_text(component),
        library_item_name(component.footprint_lib_id),
        component.side.title(),
    )


def _turned(
    component: ComponentRecord, offset_mm: tuple[float, float]
) -> tuple[float, float]:
    """Turn an offset, given in mm for an unturned part, onto the board in nm."""
    if offset_mm[0] == 0 and offset_mm[1] == 0:
        return 0, 0
    x, y = (int(float(value) * _NM_PER_MM) for value in offset_mm)
    angle = math.radians(placement_angle(component))
    cosine, sine = math.cos(angle), math.sin(angle)
    offset_x, offset_y = x * cosine + y * sine, -x * sine + y * cosine
    if component.side == "bottom":
        # The bottom's coordinates are mirrored.
        offset_x = -offset_x
    return offset_x, offset_y


def _row(
    component: ComponentRecord,
    origin_nm: tuple[int, int],
    identity: tuple[str, str, str],
    position_nm: tuple[int, int],
    offset_mm: tuple[float, float],
    turn: Optional[int],  # noqa: UP045
) -> tuple[Any, ...]:
    """Return a line placing a footprint ``offset_mm`` from a point on the board."""
    x, y = (
        _coordinate(position - origin + moved)
        for position, origin, moved in zip(
            position_nm, origin_nm, _turned(component, offset_mm)
        )
    )
    angle = placement_angle(component)
    if turn is not None:
        # Keep exact whole degrees before adding KiCad's floating point angle.
        angle = (angle + turn % 360) % 360
    return (
        *identity,
        # Six decimal millimetres retain KiCad's nanometre resolution.
        f"{x / _NM_PER_MM:.6f}",
        f"{y / _NM_PER_MM * -1:.6f}",
        angle,
        component.side,
    )


def cpl_row(
    component: ComponentRecord,
    origin_nm: tuple[int, int],
    match: Optional[CorrectionMatch],  # noqa: UP045
    identity: tuple[str, str, str],
) -> tuple[Any, ...]:
    """Return a footprint's line of the placement file, corrected by ``match``.

    ``identity`` is the reference, value and package the line gives. A
    placement KiCad's coordinates can't hold raises ValueError, which names
    the reference and the correction.
    """
    offset: tuple[float, float] = (0, 0)
    turn = None
    if match is not None:
        offset, turn = match.correction.offset, match.correction.rotation
    try:
        row = _row(
            component, origin_nm, identity, placement_centre(component), offset, turn
        )
    except (OverflowError, ValueError) as error:
        source = f"correction {match.correction.key!r}" if match else "no correction"
        raise ValueError(
            f"Cannot generate CPL for {identity[0]} ({source}): {error}"
        ) from error
    if offset[0] != 0 or offset[1] != 0:
        _LOGGER.info(
            "Fixed position of %s (%s / %s) on %s Layer by %f/%f",
            *_described(component),
            *offset,
        )
    if turn is not None:
        _LOGGER.info(
            "Fixed rotation of %s (%s / %s) on %s Layer by %d degrees",
            *_described(component),
            turn,
        )
    return row


def jlc_cpl_row(
    component: ComponentRecord,
    origin_nm: tuple[int, int],
    turn: int,
    package_origin_mm: Optional[tuple[float, float]],  # noqa: UP045
    identity: tuple[str, str, str],
) -> tuple[Any, ...]:
    """Return a footprint's line of the placement file, placed as JLC draws the part.

    ``turn`` is what JLC's footprint of the part needs added to the angle.
    ``package_origin_mm`` is where JLC's footprint has its
    own origin, measured from the anchor of the unturned KiCad footprint;
    without one the part is placed by its soldered pads, as ``cpl_row`` does.
    """
    position = component.position_nm
    if package_origin_mm is None:
        position, package_origin_mm = placement_centre(component), (0, 0)
    try:
        return _row(component, origin_nm, identity, position, package_origin_mm, turn)
    except (OverflowError, ValueError) as error:
        raise ValueError(
            f"Cannot generate CPL for {identity[0]} (JLC footprint check): {error}"
        ) from error

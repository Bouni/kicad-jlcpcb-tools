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


def _offset(
    component: ComponentRecord, offset_mm: tuple[float, float]
) -> tuple[float, float]:
    """Turn a correction's offset, given for an unturned part, onto the board."""
    if offset_mm[0] == 0 and offset_mm[1] == 0:
        return 0, 0
    x, y = (int(float(value) * _NM_PER_MM) for value in offset_mm)
    angle = math.radians(placement_angle(component))
    cosine, sine = math.cos(angle), math.sin(angle)
    offset_x, offset_y = x * cosine + y * sine, -x * sine + y * cosine
    if component.side == "bottom":
        # The bottom's coordinates are mirrored.
        offset_x = -offset_x
    _LOGGER.info(
        "Fixed position of %s (%s / %s) on %s Layer by %f/%f",
        *_described(component),
        *offset_mm,
    )
    return offset_x, offset_y


def _corrected_angle(component: ComponentRecord, correction: int) -> float:
    """Return a footprint's angle turned by a correction."""
    # Keep exact whole degrees before adding KiCad's floating point angle.
    angle = (placement_angle(component) + correction % 360) % 360
    _LOGGER.info(
        "Fixed rotation of %s (%s / %s) on %s Layer by %d degrees",
        *_described(component),
        correction,
    )
    return angle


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
    try:
        centre = placement_centre(component)
        offset: tuple[float, float] = (0, 0)
        if match is not None:
            offset = _offset(component, match.correction.offset)
        x, y = (
            _coordinate(middle - origin + moved)
            for middle, origin, moved in zip(centre, origin_nm, offset)
        )
        return (
            *identity,
            # Six decimal millimetres retain KiCad's nanometre resolution.
            f"{x / _NM_PER_MM:.6f}",
            f"{y / _NM_PER_MM * -1:.6f}",
            placement_angle(component)
            if match is None
            else _corrected_angle(component, match.correction.rotation),
            component.side,
        )
    except (OverflowError, ValueError) as error:
        source = f"correction {match.correction.key!r}" if match else "no correction"
        raise ValueError(
            f"Cannot generate CPL for {identity[0]} ({source}): {error}"
        ) from error

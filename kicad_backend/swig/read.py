"""Read the board open in KiCad's PCB editor into records.

The snapshot's reads of the board and its footprints are made here, and
nothing returned holds a SWIG object. What differs between KiCad majors is
read through the caller's dialect. Code outside the backend still makes its
own SWIG reads for what the records do not hold yet.
"""

from collections import Counter
from collections.abc import Iterable
from contextlib import suppress
import hashlib
from inspect import getattr_static
from typing import Any

from .. import BoardChanged
from ..records import (
    BoardInfo,
    BoardSnapshot,
    ComponentRecord,
    ComponentState,
    PadRecord,
    VariantDefinition,
    component_state,
    footprint_keys,
    footprint_revision,
)
from .dialects import Dialect

# FOOTPRINT_ATTR_T bits, the same in KiCad 7 to 10. KiCad 10 moved FP_DNP,
# so the dialect reads DNP instead.
_EXCLUDE_FROM_POS = 0x04
_EXCLUDE_FROM_BOM = 0x08
# PAD_ATTRIB values: PTH=0, SMD=1, CONN=2, NPTH=3.
_PAD_KINDS = ("pth", "smd", "conn", "npth")


def board_identity(board: Any) -> str:
    """Identify an open board without keeping a native handle.

    The identity includes the native address, the board UUID and the file
    name. KiCad can return several SWIG proxies for one board. Its saved UUID
    alone cannot distinguish a board reopened in the editor, and Save As
    changes the project whose settings and output paths the plugin must use.
    Objects that are not SWIG proxies fall back to Python identity.
    """
    if board is None:
        raise BoardChanged("The PCB editor no longer has an open board")
    pointer = board
    seen: set[int] = set()
    for _ in range(8):
        if getattr_static(pointer, "this", None) is None or id(pointer) in seen:
            break
        seen.add(id(pointer))
        pointer = pointer.this
    address = id(board)
    if seen:
        with suppress(TypeError, ValueError):
            address = int(pointer)
    uuid = getattr(board, "m_Uuid", None)
    uuid_text = uuid.AsString() if callable(getattr(uuid, "AsString", None)) else ""
    parts = (address, str(uuid_text), str(board.GetFileName()))
    return hashlib.sha256(repr(parts).encode("utf-8")).hexdigest()


def read_info(board: Any) -> BoardInfo:
    """Identify the open board and its file."""
    return BoardInfo(board_identity(board), str(board.GetFileName()))


def _pad(pad: Any) -> PadRecord:
    """Read one pad: its kind and whether it has a hole."""
    return PadRecord(_PAD_KINDS[int(pad.GetAttribute())], bool(pad.HasHole()))


def read_state(footprint: Any, dialect: Dialect) -> ComponentState:
    """Read a footprint's own fields and flags: its Default state."""
    attributes = int(footprint.GetAttributes())
    return component_state(
        dialect.fields(footprint),
        dnp=dialect.is_dnp(footprint),
        exclude_from_bom=bool(attributes & _EXCLUDE_FROM_BOM),
        exclude_from_pos=bool(attributes & _EXCLUDE_FROM_POS),
    )


def footprints_by_key(board: Any, keys: Iterable[str]) -> dict[str, Any]:
    """Return the board's footprints with these keys, by key.

    Footprints are keyed as a snapshot keys them (``footprint_keys``), in
    board order.
    """
    return {key: footprint for key, (footprint, _count) in targets(board, keys).items()}


def targets(board: Any, keys: Iterable[str]) -> dict[str, tuple[Any, int]]:
    """Return the board's footprints with these keys, by key, as edits find them.

    Each comes with how many of the board's footprints share its UUID.
    """
    wanted = set(keys)
    footprints = list(board.GetFootprints())
    uuids = [str(footprint.m_Uuid.AsString()) for footprint in footprints]
    counts = Counter(uuids)
    return {
        key: (footprint, counts[uuid])
        for key, footprint, uuid in zip(footprint_keys(uuids), footprints, uuids)
        if key in wanted
    }


def _identity(footprint: Any) -> tuple[str, str, str, str]:
    """Read a footprint's UUID, package, schematic symbol and side."""
    return (
        str(footprint.m_Uuid.AsString()),
        str(footprint.GetFPIDAsString()),
        str(footprint.GetPath().AsString()),
        "bottom" if footprint.IsFlipped() else "top",
    )


def live_revision(footprint: Any, uuid_count: int, state: ComponentState) -> str:
    """Return ``ComponentRecord.revision`` for a footprint read in this state.

    ``uuid_count`` is how many of the board's footprints share its UUID.
    """
    uuid, footprint_lib_id, schematic_path, side = _identity(footprint)
    return footprint_revision(
        uuid, uuid_count, footprint_lib_id, schematic_path, side, state
    )


def _component(footprint: Any, dialect: Dialect) -> ComponentRecord:
    """Read one footprint with its Default state."""
    state = read_state(footprint, dialect)
    uuid, footprint_lib_id, schematic_path, side = _identity(footprint)
    return ComponentRecord(
        uuid,
        str(footprint.GetReference()),
        footprint_lib_id,
        schematic_path,
        side,
        tuple(_pad(pad) for pad in footprint.Pads()),
        {"": state},
    )


def read_snapshot(board: Any, dialect: Dialect) -> BoardSnapshot:
    """Read every footprint of the open board in its Default state.

    ``dialect`` is the running KiCad's, from ``dialects.select``.
    """
    info = read_info(board)
    names = getattr(board, "GetVariantNamesForUI", None)
    # KiCad 10 lists its translated label for Default first.
    label = str(tuple(names())[0]) if callable(names) else "Default"
    components = tuple(
        _component(footprint, dialect) for footprint in board.GetFootprints()
    )
    return BoardSnapshot(info, (VariantDefinition("", label),), components)

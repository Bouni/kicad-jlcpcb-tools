"""Read the board open in KiCad's PCB editor into records.

The snapshot's reads of the board and its footprints are made here, and
nothing returned holds a SWIG object. What differs between KiCad majors is
read through the caller's dialect, and design variants through ``variants``. Code outside the backend still makes its
own SWIG reads for what the records do not hold yet.
"""

from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import suppress
import hashlib
from inspect import getattr_static
from typing import Any, Optional

from .. import BoardChanged
from ..guards import each, unguarded
from ..records import (
    BoardInfo,
    BoardLayer,
    BoardLayers,
    BoardSnapshot,
    ComponentRecord,
    ComponentState,
    CourtyardShape,
    PadRecord,
    VariantDefinition,
    component_state,
    footprint_keys,
    footprint_revision,
)
from .dialects import Dialect
from .variants import read_definitions, read_variant_state

# FOOTPRINT_ATTR_T bits, the same in KiCad 7 to 10. KiCad 10 moved FP_DNP,
# so the dialect reads DNP instead.
_EXCLUDE_FROM_POS = 0x04
_EXCLUDE_FROM_BOM = 0x08
# PAD_ATTRIB values: PTH=0, SMD=1, CONN=2, NPTH=3.
_PAD_KINDS = ("pth", "smd", "conn", "npth")
# PAD_SHAPE values, the same in KiCad 7 to 10; any other reads as "".
_PAD_SHAPES = (
    "circle",
    "rect",
    "oval",
    "trapezoid",
    "roundrect",
    "chamfered_rect",
    "custom",
)
# KiCad's own names for the courtyard layers, the same in KiCad 7 to 10. Their
# IDs changed in KiCad 9 (47 and 46 before, 31 and 29 after), so the layers are
# found by name, never by number.
_COURTYARD_NAMES = frozenset({"F.Courtyard", "B.Courtyard"})


def board_identity(board: Any, guard: Callable[[], None] = unguarded) -> str:
    """Identify an open board without keeping a native handle.

    The identity includes the native address, the board UUID and the file
    name. KiCad can return several SWIG proxies for one board. Its saved UUID
    alone cannot distinguish a board reopened in the editor, and Save As
    changes the project whose settings and output paths the plugin must use.
    Objects that are not SWIG proxies fall back to Python identity.

    ``guard`` runs before the first read and after every one, as for the
    backend's ``info``.
    """
    guard()
    if board is None:
        raise BoardChanged("The PCB editor no longer has an open board")
    pointer = board
    seen: set[int] = set()
    for _ in range(8):
        if getattr_static(pointer, "this", None) is None or id(pointer) in seen:
            break
        seen.add(id(pointer))
        pointer = pointer.this
        guard()
    address = id(board)
    if seen:
        with suppress(TypeError, ValueError):
            address = int(pointer)
    uuid = getattr(board, "m_Uuid", None)
    guard()
    uuid_text = uuid.AsString() if callable(getattr(uuid, "AsString", None)) else ""
    guard()
    filename = str(board.GetFileName())
    guard()
    parts = (address, str(uuid_text), filename)
    return hashlib.sha256(repr(parts).encode("utf-8")).hexdigest()


def _info(
    board: Any, has_variants: bool, guard: Callable[[], None] = unguarded
) -> BoardInfo:
    """Identify the open board and its file."""
    token = board_identity(board, guard)
    filename = str(board.GetFileName())
    guard()
    return BoardInfo(token, filename, has_variants)


def read_info(board: Any, dialect: Dialect, guard: Callable[[], None]) -> BoardInfo:
    """Identify the open board and its file, and say whether it has design variants."""
    guard()
    has_variants = (
        dialect.holds_variants and len(tuple(board.GetVariantNamesForUI())) > 1
    )
    return _info(board, has_variants, guard)


def _pad_shape(value: int) -> str:
    """Return a PAD_SHAPE value's name, or "" for a value this reader does not know."""
    return _PAD_SHAPES[value] if 0 <= value < len(_PAD_SHAPES) else ""


def _xy(point: Any) -> tuple[int, int]:
    """Return a KiCad point's coordinates."""
    return int(point.x), int(point.y)


def _box(item: Any) -> tuple[int, int, int, int]:
    """Return the left, top, right and bottom of the box KiCad draws around an item."""
    box = item.GetBoundingBox()
    return (
        int(box.GetLeft()),
        int(box.GetTop()),
        int(box.GetRight()),
        int(box.GetBottom()),
    )


def _pad(pad: Any, side_copper: Optional[int]) -> PadRecord:  # noqa: UP045
    """Read one pad as KiCad has it on the board.

    Where pads have padstacks, the size and shape are the land on
    ``side_copper``, the copper layer of the footprint's own side. Without a
    layer KiCad's bindings read front copper, and flipping a footprint to the
    back swaps its front and back lands, so a pad whose lands differ would
    read differently on each side. ``None`` reads a KiCad whose pads have one
    land.
    """
    if side_copper is None:
        size, shape = pad.GetSize(), pad.GetShape()
    else:
        size, shape = pad.GetSize(side_copper), pad.GetShape(side_copper)
    return PadRecord(
        _PAD_KINDS[int(pad.GetAttribute())],
        bool(pad.HasHole()),
        str(pad.GetNumber()),
        _xy(pad.GetPosition()),
        _xy(size),
        float(pad.GetOrientation().AsDegrees()),
        _pad_shape(int(shape)),
        str(pad.GetPinFunction()),
        bool(pad.IsOnCopperLayer()),
        _box(pad),
    )


class _CourtyardLayers:
    """Tell a board's courtyard layers by KiCad's own name for each layer.

    ``GetStandardLayerName`` gives KiCad's name, which a user's layer names
    never replace, and is asked once per layer.
    """

    def __init__(self, board: Any) -> None:
        self._board = board
        self._known: dict[int, bool] = {}

    def __contains__(self, layer: int) -> bool:
        """Return whether ``layer`` is a courtyard layer."""
        if layer not in self._known:
            name = str(self._board.GetStandardLayerName(layer))
            self._known[layer] = name in _COURTYARD_NAMES
        return self._known[layer]


def board_layer(
    board: Any, layer: int, check: Callable[[], None] = unguarded
) -> BoardLayer:
    """Name one of KiCad's layer numbers, which changed in KiCad 9."""
    name = str(board.GetStandardLayerName(layer))
    check()
    return BoardLayer(name, str(board.GetLayerName(layer)))


def read_layers(board: Any, check: Callable[[], None] = unguarded) -> BoardLayers:
    """Read which layers a board has and what it calls them.

    ``check`` is called before each of the board's getters.
    """
    check()
    copper = int(board.GetCopperLayerCount())
    check()
    enabled = board.GetEnabledLayers()  # The board's own set, not a copy of it.
    check()
    layers = enabled.Seq()
    return BoardLayers(
        copper,
        tuple(board_layer(board, layer, check) for layer in each(layers, check)),
    )


def _courtyard(
    footprint: Any, layers: _CourtyardLayers, shape_class: str
) -> tuple[CourtyardShape, ...]:
    """Read the shapes on the footprint's courtyard layers, in KiCad's order.

    The graphic items are read by index, as base items, and only those on a
    courtyard layer are cast to their own class. Most of a footprint's graphics
    are silkscreen and fabrication drawing, and on a detailed board casting
    every one costs more than the rest of the snapshot. Indexing also works
    where iterating does not: KiCad's ``__iter__`` for its drawings containers
    calls the ``next()`` that SWIG 4.5 removed, so a KiCad older than 10.0.7
    built with SWIG 4.5 raises on iterating them.

    Only drawn shapes count, the items whose class is ``shape_class``: a
    footprint's graphic items also hold texts, text boxes, dimensions, tables
    and barcodes, and a text on a courtyard layer bounds nothing and has no
    stroke width.
    """
    graphics = footprint.GraphicalItems()
    shapes = []
    for index in range(len(graphics)):
        base = graphics[index]
        if int(base.GetLayer()) not in layers:
            continue
        item = base.Cast()
        if str(item.GetClass()) != shape_class:
            continue
        shapes.append(CourtyardShape(_box(item), int(item.GetWidth())))
    return tuple(shapes)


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


def _component(
    footprint: Any,
    dialect: Dialect,
    courtyard_layers: _CourtyardLayers,
    variants: tuple[str, ...],
) -> ComponentRecord:
    """Read one footprint with its Default state and its state in each of ``variants``."""
    state = read_state(footprint, dialect)
    states = {"": state}
    for name in variants:
        states[name] = read_variant_state(footprint, name, state)
    uuid, footprint_lib_id, schematic_path, side = _identity(footprint)
    # A footprint's layer is its side's copper, F.Cu or B.Cu.
    side_copper = int(footprint.GetLayer()) if dialect.padstacks else None
    return ComponentRecord(
        uuid,
        str(footprint.GetReference()),
        footprint_lib_id,
        schematic_path,
        side,
        _xy(footprint.GetPosition()),
        float(footprint.GetOrientation().AsDegrees()),
        tuple(_pad(pad, side_copper) for pad in footprint.Pads()),
        _courtyard(footprint, courtyard_layers, dialect.footprint_shape_class),
        states,
    )


def read_snapshot(board: Any, dialect: Dialect) -> BoardSnapshot:
    """Read every footprint of the open board in every design variant it has.

    ``dialect`` is the running KiCad's, from ``dialects.select``. A KiCad
    without design variants has Default only.
    """
    if dialect.holds_variants:
        definitions = read_definitions(board)
        current = str(board.GetCurrentVariant())
    else:
        definitions, current = (VariantDefinition("", "Default"),), ""
    named = tuple(definition.name for definition in definitions[1:])
    layers = _CourtyardLayers(board)
    components = tuple(
        _component(footprint, dialect, layers, named)
        for footprint in board.GetFootprints()
    )
    return BoardSnapshot(
        _info(board, bool(named)),
        definitions,
        components,
        _xy(board.GetDesignSettings().GetAuxOrigin()),
        current,
    )

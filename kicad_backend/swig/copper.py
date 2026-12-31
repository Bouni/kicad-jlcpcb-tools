"""Read a board's copper into records: its tracks, and its pads' and vias' lands.

KiCad gives each land and each arc its shape on every layer it is on, so none
of KiCad's padstack, flashing or annular-ring rules is repeated here. A land
KiCad cannot describe precisely is left out: whoever reads the records may
only leave out copper that a land is known to cover.
"""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
import math
from typing import Any, Optional

from .. import BackendError
from ..guards import each, unguarded
from ..records import CopperFacts, CopperLand, CopperPolygon, CopperTrack, NetClassFacts
from .board_items import collection_items, has_collection
from .context_records import read_context_records
from .net_classes import read_coupled_nets

_Point = tuple[int, int]
_WantsOutline = Callable[[CopperTrack, Sequence[CopperLand]], bool]
# What a getter raises that this KiCad lacks, or that has nothing to give.
_UNREADABLE = (AttributeError, TypeError, ValueError, RuntimeError, OverflowError)


def _canonical_layer_name(layer_id: int, pcbnew: Any) -> str:
    """Resolve constant names without depending on user-renamed layer labels."""
    names = ("F_Cu",) + tuple(f"In{index}_Cu" for index in range(1, 31)) + ("B_Cu",)
    for name in names:
        if getattr(pcbnew, name, None) == layer_id:
            return name.replace("_", ".")
    raise BackendError(f"Cannot resolve copper layer {layer_id}.")


def copper_layers(
    board: Any, pcbnew: Any, check: Callable[[], None] = unguarded
) -> dict[str, int]:
    """Return enabled copper names in physical stack order using runtime IDs."""
    try:
        enabled = board.GetEnabledLayers()  # The board's own set, not a copy of it.
        check()
        layer_ids = tuple(enabled.CuStack())
    except AttributeError as error:
        raise BackendError("KiCad cannot enumerate enabled copper layers.") from error
    layers = {}
    for layer_id in layer_ids:
        if hasattr(pcbnew, "LayerName"):
            name = str(pcbnew.LayerName(layer_id))
        else:
            name = _canonical_layer_name(layer_id, pcbnew)
        if not name.endswith(".Cu") or name in layers:
            raise BackendError("KiCad returned an invalid copper-layer stack.")
        layers[name] = int(layer_id)
    return layers


def _point(value: Any) -> _Point:
    """Copy a KiCad point without retaining a SWIG reference."""
    return int(value.x), int(value.y)


def _uuid(item: Any) -> str:
    """Return an item's UUID, or "" for one that has none."""
    getter = getattr(getattr(item, "m_Uuid", None), "AsString", None)
    return str(getter()) if callable(getter) else ""


def _net(item: Any) -> str:
    """Return the name of an item's net, or "" for none."""
    return str(item.GetNetname()) if hasattr(item, "GetNetname") else ""


def _is_via(item: Any, pcbnew: Any) -> bool:
    """Exclude vias before inspecting the PCB_TRACK base-class API."""
    via_class = getattr(pcbnew, "PCB_VIA", None)
    if isinstance(via_class, type) and isinstance(item, via_class):
        return True
    class_name = (
        str(item.GetClass()) if hasattr(item, "GetClass") else type(item).__name__
    )
    return "VIA" in class_name.upper()


def _is_arc(item: Any, pcbnew: Any) -> bool:
    """Recognize native arcs even when bindings omit their midpoint getter."""
    arc_class = getattr(pcbnew, "PCB_ARC", None)
    if isinstance(arc_class, type) and isinstance(item, arc_class):
        return True
    class_getter = getattr(item, "GetClass", None)
    return hasattr(item, "GetMid") or (
        callable(class_getter) and str(class_getter()).upper() == "PCB_ARC"
    )


def _polygons(
    item: Any, layer_id: int, pcbnew: Any, *, outside: bool = False
) -> tuple[CopperPolygon, ...]:
    """Copy native copper contours, never retaining their owner or SWIG vertices.

    KiCad applies the actual native shape, stroke, caps, rotation and offsets.
    Pads use inner polygons; arc strokes use outer polygons. Together these
    bounds prove containment without relying on sampled arc centerlines.
    """
    native = pcbnew.SHAPE_POLY_SET()
    location = pcbnew.ERROR_OUTSIDE if outside else pcbnew.ERROR_INSIDE
    item.TransformShapeToPolygon(native, layer_id, 0, 1, location)
    polygons: list[CopperPolygon] = []
    for index in range(native.OutlineCount()):
        chains = (native.Outline(index),) + tuple(
            native.Hole(index, hole) for hole in range(native.HoleCount(index))
        )
        contours = tuple(
            tuple(_point(chain.CPoint(point)) for point in range(chain.PointCount()))
            for chain in chains
        )
        if any(
            len(contour) < 3
            or sum(
                a[0] * b[1] - b[0] * a[1]
                for a, b in zip(contour, contour[1:] + contour[:1])
            )
            == 0
            for contour in contours
        ):
            raise ValueError("KiCad returned an incomplete copper perimeter.")
        polygons.append(contours)
    return tuple(polygons)


def _flashed_layers(item: Any, layers: dict[str, int]) -> list[tuple[str, int]]:
    """Return the copper layers KiCad says an item has a land on.

    A layer it merely belongs to can have none: KiCad drops unused lands.
    """
    flash = getattr(item, "FlashLayer", None)
    if not callable(flash):
        return []
    flashed = []
    for name, layer_id in layers.items():
        try:
            if flash(layer_id):
                flashed.append((name, layer_id))
        except _UNREADABLE:
            continue
    return flashed


def _via_lands(via: Any, layers: dict[str, int]) -> list[CopperLand]:
    """Read a via's land on each copper layer it has one on."""
    flashed = _flashed_layers(via, layers)
    if not flashed:
        return []
    uuid, net = _uuid(via), _net(via)
    try:
        center = _point(via.GetPosition())
    except _UNREADABLE:
        return []
    lands = []
    for name, layer_id in flashed:
        try:
            # KiCad 10 padstacks may have different diameters on each layer.
            # The inherited no-argument width is not physical-layer evidence.
            width = int(via.GetWidth(layer_id))
        except _UNREADABLE:
            continue
        if width > 0:
            lands.append(
                CopperLand(uuid, "via", name, net, "circle", center, (width, width))
            )
    return lands


def _rotation_deg(pad: Any) -> float:
    """Read pad orientation in degrees for local-frame containment."""
    getter = getattr(pad, "GetOrientationDegrees", None)
    if callable(getter):
        return float(getter())
    # An angle that does not say it is in degrees could be in any unit.
    return float(pad.GetOrientation().AsDegrees())


def _shape_name(shape: Any, pcbnew: Any) -> str:
    """Recognize primitives explicitly; all other shapes need a native perimeter."""
    for name in ("circle", "oval", "rect", "roundrect"):
        native = getattr(pcbnew, "PAD_SHAPE_" + name.upper(), None)
        if native is not None and shape == native:
            return name
    return "polygon"


def _pad_lands(
    pad: Any, footprint_uuid: str, layers: dict[str, int], pcbnew: Any
) -> list[CopperLand]:
    """Read a pad's land on each copper layer it has one on."""
    flashed = _flashed_layers(pad, layers)
    if not flashed:
        return []
    uuid, net = _uuid(pad), _net(pad)
    number_getter = getattr(pad, "GetNumber", None)
    number = str(number_getter()) if callable(number_getter) else ""
    try:
        rotation = _rotation_deg(pad)
    except _UNREADABLE:
        return []
    if not math.isfinite(rotation):
        return []
    lands = []
    for name, layer_id in flashed:
        try:
            # No-argument size/shape are F.Cu compatibility getters.
            # ShapePos includes the native layer offset and its rotation.
            size = pad.GetSize(layer_id)
            width, height = int(size.x), int(size.y)
            center = _point(pad.ShapePos(layer_id))
            shape = _shape_name(pad.GetShape(layer_id), pcbnew)
            radius = (
                int(pad.GetRoundRectCornerRadius(layer_id))
                if shape == "roundrect"
                else 0
            )
            polygons = _polygons(pad, layer_id, pcbnew) if shape == "polygon" else ()
        except _UNREADABLE:
            continue
        if width <= 0 or height <= 0 or (shape == "polygon" and not polygons):
            continue
        if radius < 0 or radius * 2 > min(width, height):
            continue
        lands.append(
            CopperLand(
                uuid,
                "pad",
                name,
                net,
                shape,
                center,
                (width, height),
                rotation,
                radius,
                polygons,
                footprint_uuid,
                number,
            )
        )
    return lands


def _arc_center(arc: Any) -> tuple[Optional[_Point], Optional[float]]:  # noqa: UP045
    """Return an arc's centre and radius, or None for each KiCad does not give."""
    center_getter = getattr(arc, "GetPosition", None)
    radius_getter = getattr(arc, "GetRadius", None)
    try:
        center = _point(center_getter()) if callable(center_getter) else None
        radius = float(radius_getter()) if callable(radius_getter) else math.nan
    except _UNREADABLE:
        return None, None
    return center, radius if math.isfinite(radius) and radius > 0 else None


def _track(
    item: Any,
    layer: str,
    lands: Sequence[CopperLand],
    pcbnew: Any,
    wants_outline: _WantsOutline,
) -> CopperTrack:
    """Read a track segment or an arc."""
    start, end = _point(item.GetStart()), _point(item.GetEnd())
    track = CopperTrack(
        _uuid(item), layer, str(item.GetNetname()), int(item.GetWidth()), start, end
    )
    if not _is_arc(item, pcbnew):
        return track
    midpoint = getattr(item, "GetMid", None)
    if not callable(midpoint):
        raise BackendError("KiCad cannot read the native arc midpoint.")
    center, radius = _arc_center(item)
    arc = replace(
        track,
        arc_mid_nm=_point(midpoint()),
        arc_center_nm=center,
        arc_radius_nm=radius,
    )
    if not wants_outline(arc, lands):
        return arc
    try:
        outline = _polygons(item, int(item.GetLayer()), pcbnew, outside=True)
    except _UNREADABLE:
        return arc
    return replace(arc, outline=outline)


def _bounds(board: Any) -> Optional[tuple[int, int, int, int]]:  # noqa: UP045
    """Return the box around the board's edges, or None for a board without any."""
    getter = getattr(board, "GetBoardEdgesBoundingBox", None)
    if not callable(getter):
        return None
    box = getter()
    left, top = int(box.GetX()), int(box.GetY())
    right, bottom = left + int(box.GetWidth()), top + int(box.GetHeight())
    return (left, top, right, bottom) if right > left and bottom > top else None


def read_lands(
    board: Any,
    vias: Iterable[Any],
    layers: dict[str, int],
    pcbnew: Any,
    check: Callable[[], None] = unguarded,
) -> tuple[CopperLand, ...]:
    """Read every via's and pad's lands, in board order."""
    lands: list[CopperLand] = []
    for via in each(vias, check):
        lands.extend(_via_lands(via, layers))
    footprints = (
        collection_items(board, "GetFootprints", check)
        if has_collection(board, "GetFootprints")
        else ()
    )
    for footprint in each(footprints, check):
        uuid = _uuid(footprint)
        pads = footprint.Pads() if hasattr(footprint, "Pads") else ()
        for pad in each(pads, check):
            lands.extend(_pad_lands(pad, uuid, layers, pcbnew))
    return tuple(lands)


def read_copper_facts(
    board: Any,
    net_classes: NetClassFacts,
    pcbnew: Any,
    unplotted_layers: frozenset[str],
    wants_outline: _WantsOutline,
    check: Callable[[], None] = unguarded,
) -> CopperFacts:
    """Read ``board``'s copper and what surrounds it, without changing the board.

    The caller reads the net classes, which may not be this board's own.
    ``check`` is called before each of the board's own getters and each item.
    """
    check()
    layers = copper_layers(board, pcbnew, check)
    names = {layer_id: name for name, layer_id in layers.items()}
    vias, routed = [], []
    check()
    for item in each(collection_items(board, "GetTracks", check), check):
        (vias if _is_via(item, pcbnew) else routed).append(item)
    lands = read_lands(board, vias, layers, pcbnew, check)
    tracks = tuple(
        _track(item, names[int(item.GetLayer())], lands, pcbnew, wants_outline)
        for item in each(routed, check)
        if int(item.GetLayer()) in names
    )
    bounds = _bounds(board)
    return CopperFacts(
        tuple(layers),
        tracks,
        lands,
        bounds,
        net_classes,
        read_coupled_nets(board, check),
        tuple(read_context_records(board, pcbnew, vias, unplotted_layers, check)),
    )

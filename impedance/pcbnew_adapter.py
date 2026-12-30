"""Copy live KiCad geometry into immutable impedance records."""

from collections.abc import Iterable
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Optional

from .board_items import (
    BackendError,
    collection_items,
    read_context_records,
    read_coupled_nets,
    read_net_classes,
)
from .model import BoardSnapshot, Bounds, CopperFeature, CopperPolygon, Trace
from .net_metadata import netclass_context, pairing_context
from .project_context import ProjectContextError, project_context_records
from .render_context import CONTEXT_POLICY_VERSION, unplotted_layers

Point = tuple[int, int]
_FLASH_READ_ERRORS = (
    AttributeError,
    TypeError,
    ValueError,
    RuntimeError,
    OverflowError,
)


class BoardSnapshotError(RuntimeError):
    """Report unavailable or invalid live-board geometry."""


def copper_layers(board: Any, pcbnew_module: Any) -> dict[str, int]:
    """Return enabled copper names in physical stack order using runtime IDs."""
    try:
        layer_ids = tuple(board.GetEnabledLayers().CuStack())
    except AttributeError as error:
        raise BoardSnapshotError(
            "KiCad cannot enumerate enabled copper layers."
        ) from error
    layers = {}
    for layer_id in layer_ids:
        if hasattr(pcbnew_module, "LayerName"):
            name = str(pcbnew_module.LayerName(layer_id))
        else:
            name = _canonical_layer_name(layer_id, pcbnew_module)
        if not name.endswith(".Cu") or name in layers:
            raise BoardSnapshotError("KiCad returned an invalid copper-layer stack.")
        layers[name] = int(layer_id)
    return layers


def _canonical_layer_name(layer_id: int, pcbnew_module: Any) -> str:
    """Resolve constant names without depending on user-renamed layer labels."""
    names = ("F_Cu",) + tuple(f"In{index}_Cu" for index in range(1, 31)) + ("B_Cu",)
    for name in names:
        if getattr(pcbnew_module, name, None) == layer_id:
            return name.replace("_", ".")
    raise BoardSnapshotError(f"Cannot resolve copper layer {layer_id}.")


def _point(value: Any) -> Point:
    """Copy a KiCad point without retaining a SWIG reference."""
    return int(value.x), int(value.y)


def _is_via(item: Any, pcbnew_module: Any) -> bool:
    """Exclude vias before inspecting the PCB_TRACK base-class API."""
    via_class = getattr(pcbnew_module, "PCB_VIA", None)
    if isinstance(via_class, type) and isinstance(item, via_class):
        return True
    class_name = (
        str(item.GetClass()) if hasattr(item, "GetClass") else type(item).__name__
    )
    return "VIA" in class_name.upper()


def _is_arc(item: Any, pcbnew_module: Any) -> bool:
    """Recognize native arcs even when bindings omit their midpoint getter."""
    arc_class = getattr(pcbnew_module, "PCB_ARC", None)
    if isinstance(arc_class, type) and isinstance(item, arc_class):
        return True
    class_getter = getattr(item, "GetClass", None)
    return hasattr(item, "GetMid") or (
        callable(class_getter) and str(class_getter()).upper() == "PCB_ARC"
    )


def _feature_id(item: Any, data: tuple[Any, ...]) -> str:
    """Stable identity for one pad/via copper flash on one layer."""
    return _feature_id_from_uuid(_feature_uuid(item), data)


def _feature_uuid(item: Any) -> Optional[str]:
    """Read one item-wide native UUID, preserving missing-UUID geometry fallback."""
    uuid = getattr(item, "m_Uuid", None)
    if uuid is not None and hasattr(uuid, "AsString"):
        return f"{uuid.AsString()}"
    return None


def _feature_id_from_uuid(uuid: Optional[str], data: tuple[Any, ...]) -> str:
    """Bind a freshly read native UUID or exact fallback geometry to one layer."""
    if uuid is not None:
        # One physical item can flash multiple copper layers; bind the layer in.
        layer = data[1] if len(data) > 1 else ""
        return f"{uuid}:{layer}"
    serialized = json.dumps(data, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(serialized.encode("ascii")).hexdigest()


def _footprint_id(footprint: Any) -> str:
    """Copy authoritative native ownership without guessing from pad geometry."""
    uuid = getattr(footprint, "m_Uuid", None)
    getter = getattr(uuid, "AsString", None)
    if not callable(getter):
        return ""
    value = str(getter())
    return value if value.strip() else ""


def _pad_shape_name(shape: Any, pcbnew_module: Any) -> str:
    """Recognize primitives explicitly; all other shapes need a native perimeter."""
    for name in ("circle", "oval", "rect", "roundrect"):
        native = getattr(pcbnew_module, "PAD_SHAPE_" + name.upper(), None)
        if native is not None and shape == native:
            return name
    return "polygon"


def _copper_polygons(
    item: Any, layer_id: int, pcbnew_module: Any, *, outside: bool = False
) -> tuple[CopperPolygon, ...]:
    """Copy native copper contours, never retaining their owner or SWIG vertices.

    KiCad applies the actual native shape, stroke, caps, rotation and offsets.
    Pads use inner polygons; arc strokes use outer polygons. Together these
    bounds prove containment without relying on sampled arc centerlines.
    """
    native = pcbnew_module.SHAPE_POLY_SET()
    location = pcbnew_module.ERROR_OUTSIDE if outside else pcbnew_module.ERROR_INSIDE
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


def _arc_needs_copper_polygons(
    layer: str,
    net: str,
    endpoints: tuple[Point, Point],
    features: tuple[CopperFeature, ...],
) -> bool:
    """Require stroke proof only when a same-net flash could contain both ends."""
    for feature in features:
        if feature.layer != layer or feature.net != net:
            continue
        if feature.shape == "polygon":
            points = tuple(
                point for polygon in feature.polygons for point in polygon[0]
            )
            bounds = (
                min(x for x, _ in points),
                min(y for _, y in points),
                max(x for x, _ in points),
                max(y for _, y in points),
            )
        else:
            # A rotation-independent enclosing square is sufficient to reject
            # remote arcs cheaply. It never authorizes excluding any copper.
            radius = math.ceil(math.hypot(feature.size_x_nm, feature.size_y_nm) / 2)
            x, y = feature.center
            bounds = (x - radius, y - radius, x + radius, y + radius)
        if all(
            bounds[0] - 1 <= x <= bounds[2] + 1 and bounds[1] - 1 <= y <= bounds[3] + 1
            for x, y in endpoints
        ):
            return True
    return False


def _arc_copper_polygons(
    item: Any,
    pcbnew_module: Any,
    layer_id: int,
    layer: str,
    net: str,
    endpoints: tuple[Point, Point],
    features: tuple[CopperFeature, ...],
) -> tuple[CopperPolygon, ...]:
    """Request native stroke proof only when a same-net flash could contain it."""
    if _arc_needs_copper_polygons(layer, net, endpoints, features):
        try:
            return _copper_polygons(item, layer_id, pcbnew_module, outside=True)
        except _FLASH_READ_ERRORS:
            return ()
    return ()


def _pad_rotation_deg(pad: Any) -> float:
    """Read pad orientation in degrees for local-frame containment."""
    getter = getattr(pad, "GetOrientationDegrees", None)
    if callable(getter):
        return float(getter())
    orientation = getattr(pad, "GetOrientation", None)
    if callable(orientation):
        value = orientation()
        as_degrees = getattr(value, "AsDegrees", None)
        if callable(as_degrees):
            return float(as_degrees())
    raise BoardSnapshotError(
        "KiCad cannot read the pad orientation for copper coverage."
    )


def _item_on_layer(item: Any, layer_id: int) -> bool:
    """Require an actual native flash; layer membership alone cannot prove copper."""
    flash = getattr(item, "FlashLayer", None)
    if callable(flash):
        try:
            return bool(flash(layer_id))
        except _FLASH_READ_ERRORS:
            return False
    return False


def _copper_features(
    board: Any,
    pcbnew_module: Any,
    layers: dict[str, int],
    *,
    tracks: Optional[Iterable[Any]] = None,
) -> tuple[CopperFeature, ...]:
    """Collect fresh flashes, sharing item-wide values only inside this call."""
    features: list[CopperFeature] = []
    for item in collection_items(board, "GetTracks") if tracks is None else tracks:
        if not _is_via(item, pcbnew_module):
            continue
        net = str(item.GetNetname()) if hasattr(item, "GetNetname") else ""
        center: Optional[Point] = None
        uuid: Optional[str] = None
        uuid_read = False
        for layer_name, layer_id in layers.items():
            if not _item_on_layer(item, layer_id):
                continue
            try:
                # KiCad 10 padstacks may have different diameters on each layer.
                # The inherited no-argument width is not physical-layer evidence.
                width = int(item.GetWidth(layer_id))
                if center is None:
                    center = _point(item.GetPosition())
            except _FLASH_READ_ERRORS:
                continue
            if width <= 0:
                continue
            if not uuid_read:
                uuid = _feature_uuid(item)
                uuid_read = True
            feature_id = _feature_id_from_uuid(
                uuid, ("via", layer_name, net, width, center)
            )
            features.append(
                CopperFeature(
                    feature_id=feature_id,
                    net=net,
                    layer=layer_name,
                    kind="via",
                    shape="circle",
                    center=center,
                    size_x_nm=width,
                    size_y_nm=width,
                )
            )
    footprints = board.GetFootprints() if hasattr(board, "GetFootprints") else ()
    for footprint in footprints:
        footprint_id = _footprint_id(footprint)
        pads = footprint.Pads() if hasattr(footprint, "Pads") else ()
        for pad in pads:
            net = str(pad.GetNetname()) if hasattr(pad, "GetNetname") else ""
            number_getter = getattr(pad, "GetNumber", None)
            pad_number = str(number_getter()) if callable(number_getter) else ""
            pad_rotation: Optional[float] = None
            uuid = None
            uuid_read = False
            for layer_name, layer_id in layers.items():
                if not _item_on_layer(pad, layer_id):
                    continue
                try:
                    # No-argument size/shape are F.Cu compatibility getters.
                    # ShapePos includes the native layer offset and its rotation.
                    size = pad.GetSize(layer_id)
                    size_x, size_y = int(size.x), int(size.y)
                    center = _point(pad.ShapePos(layer_id))
                    shape = _pad_shape_name(pad.GetShape(layer_id), pcbnew_module)
                    rotation = (
                        _pad_rotation_deg(pad) if pad_rotation is None else pad_rotation
                    )
                    if math.isfinite(rotation):
                        pad_rotation = rotation
                    radius = (
                        int(pad.GetRoundRectCornerRadius(layer_id))
                        if shape == "roundrect"
                        else 0
                    )
                    polygons = (
                        _copper_polygons(pad, layer_id, pcbnew_module)
                        if shape == "polygon"
                        else ()
                    )
                except _FLASH_READ_ERRORS:
                    # Missing precise APIs cannot justify excluding any route.
                    continue
                if size_x <= 0 or size_y <= 0 or not math.isfinite(rotation):
                    continue
                if shape == "polygon" and not polygons:
                    continue
                if radius < 0 or radius * 2 > min(size_x, size_y):
                    continue
                if not uuid_read:
                    uuid = _feature_uuid(pad)
                    uuid_read = True
                feature_id = _feature_id_from_uuid(
                    uuid,
                    (
                        "pad",
                        layer_name,
                        net,
                        shape,
                        size_x,
                        size_y,
                        center,
                        rotation,
                        radius,
                        polygons,
                    ),
                )
                features.append(
                    CopperFeature(
                        feature_id=feature_id,
                        net=net,
                        layer=layer_name,
                        kind="pad",
                        shape=shape,
                        center=center,
                        size_x_nm=size_x,
                        size_y_nm=size_y,
                        rotation_deg=rotation,
                        corner_radius_nm=radius,
                        polygons=polygons,
                        footprint_id=footprint_id,
                        pad_number=pad_number,
                    )
                )
    return tuple(sorted(features, key=lambda feature: feature.feature_id))


def sample_arc(
    start: Point, middle: Point, end: Point, width_nm: int
) -> tuple[Point, ...]:
    """Approximate a three-point arc, retaining endpoints and cardinal extrema."""
    bx, by = middle[0] - start[0], middle[1] - start[1]
    cx, cy = end[0] - start[0], end[1] - start[1]
    determinant = 2 * (bx * cy - by * cx)
    if determinant == 0:
        return (start, middle, end) if middle not in (start, end) else (start, end)
    center_x = ((bx * bx + by * by) * cy - (cx * cx + cy * cy) * by) / determinant
    center_y = (bx * (cx * cx + cy * cy) - cx * (bx * bx + by * by)) / determinant
    radius = math.hypot(center_x, center_y)
    angle_start = math.atan2(-center_y, -center_x)
    angle_mid = math.atan2(by - center_y, bx - center_x)
    angle_end = math.atan2(cy - center_y, cx - center_x)
    tau = 2 * math.pi
    ccw_sweep = (angle_end - angle_start) % tau
    midpoint_sweep = (angle_mid - angle_start) % tau
    sweep = ccw_sweep if midpoint_sweep <= ccw_sweep else ccw_sweep - tau
    error_nm = max(1.0, min(2_000.0, width_nm / 20))
    step = 2 * math.acos(max(-1.0, 1 - min(error_nm / radius, 1)))
    count = max(1, math.ceil(abs(sweep) / max(step, 1e-9)))
    if count > 65_536:
        raise BoardSnapshotError("An arc is too large to render accurately.")
    fractions = {index / count for index in range(count + 1)}
    for angle in (0, math.pi / 2, math.pi, 3 * math.pi / 2, angle_mid):
        distance = (
            (angle - angle_start) % tau if sweep > 0 else -((angle_start - angle) % tau)
        )
        fraction = distance / sweep
        if 0 <= fraction <= 1:
            fractions.add(fraction)
    result = [
        (
            round(
                start[0] + center_x + radius * math.cos(angle_start + fraction * sweep)
            ),
            round(
                start[1] + center_y + radius * math.sin(angle_start + fraction * sweep)
            ),
        )
        for fraction in sorted(fractions)
    ]
    result[0], result[-1] = start, end
    return tuple(dict.fromkeys(result))


def _trace_id(item: Any, data: tuple[Any, ...]) -> str:
    """Use a persistent item UUID, falling back to an exact geometry digest."""
    uuid = getattr(item, "m_Uuid", None)
    if uuid is not None and hasattr(uuid, "AsString"):
        return str(uuid.AsString())
    serialized = json.dumps(data, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(serialized.encode("ascii")).hexdigest()


def _context_digest(
    board: Any,
    pcbnew_module: Any,
    vias: Iterable[Any],
    copper_names: tuple[str, ...],
) -> str:
    """Hash rendered context, including fills, without changing the live board."""
    records = [f"render-context:version:{CONTEXT_POLICY_VERSION}"]
    try:
        records.extend(
            read_context_records(
                board, pcbnew_module, vias, unplotted_layers(copper_names)
            )
        )
        filename_getter = getattr(board, "GetFileName", None)
        filename = str(filename_getter()) if callable(filename_getter) else ""
        if filename:
            records.extend(project_context_records(Path(filename)))
    except (BackendError, ProjectContextError) as error:
        raise BoardSnapshotError(str(error)) from error
    return hashlib.sha256(
        json.dumps(sorted(records), ensure_ascii=True).encode("ascii")
    ).hexdigest()


def _board_bounds(board: Any) -> Optional[Bounds]:
    """Read the same physical outline used to frame native capture images."""
    getter = getattr(board, "GetBoardEdgesBoundingBox", None)
    if not callable(getter):
        return None
    box = getter()
    left, top = int(box.GetX()), int(box.GetY())
    right, bottom = left + int(box.GetWidth()), top + int(box.GetHeight())
    return (left, top, right, bottom) if right > left and bottom > top else None


def snapshot_board(
    board: Any, pcbnew_module: Any, *, netclass_source: Any = None
) -> BoardSnapshot:
    """Read board geometry, optionally resolving net classes from its live source.

    Detached plot boards can retain default net settings after project assignment.
    Read class metadata separately without sharing or replacing native settings;
    tracks, rendered context and differential pairing always come from ``board``.
    """
    layers = copper_layers(board, pcbnew_module)
    names_by_id = {value: name for name, value in layers.items()}
    track_items = collection_items(board, "GetTracks")
    features = _copper_features(board, pcbnew_module, layers, tracks=track_items)
    traces = []
    vias = []
    for item in track_items:
        if _is_via(item, pcbnew_module):
            vias.append(item)
            continue
        layer = names_by_id.get(int(item.GetLayer()))
        if layer is None:
            continue
        width = int(item.GetWidth())
        start, end = _point(item.GetStart()), _point(item.GetEnd())
        is_native_arc = _is_arc(item, pcbnew_module)
        midpoint_getter = getattr(item, "GetMid", None)
        if is_native_arc and not callable(midpoint_getter):
            raise BoardSnapshotError("KiCad cannot read the native arc midpoint.")
        native_midpoint = _point(midpoint_getter()) if is_native_arc else None
        center_getter = getattr(item, "GetPosition", None)
        radius_getter = getattr(item, "GetRadius", None)
        native_center, native_radius = None, None
        if is_native_arc:
            try:
                if callable(center_getter):
                    native_center = _point(center_getter())
                if callable(radius_getter):
                    value = float(radius_getter())
                    native_radius = (
                        value if math.isfinite(value) and value > 0 else None
                    )
            except (AttributeError, TypeError, RuntimeError, OverflowError, ValueError):
                # Rendering remains available when optional effective geometry
                # cannot establish an authoritative spacing measurement.
                native_center, native_radius = None, None
        points = (
            sample_arc(start, native_midpoint, end, width)
            if native_midpoint is not None
            else (start, end)
        )
        net = str(item.GetNetname())
        traces.append(
            Trace(
                _trace_id(item, (layer, net, width, points)),
                layer,
                net,
                width,
                points,
                is_native_arc=is_native_arc,
                native_arc_midpoint=native_midpoint,
                native_arc_center=native_center,
                native_arc_radius_nm=native_radius,
                copper_polygons=(
                    _arc_copper_polygons(
                        item,
                        pcbnew_module,
                        int(item.GetLayer()),
                        layer,
                        net,
                        (start, end),
                        features,
                    )
                    if is_native_arc
                    else ()
                ),
            )
        )
    net_classes = netclass_context(
        read_net_classes(board if netclass_source is None else netclass_source),
        (trace.net for trace in traces),
    )
    differential_pairs = pairing_context(
        read_coupled_nets(board), (trace.net for trace in traces)
    )
    return BoardSnapshot(
        tuple(layers),
        tuple(sorted(traces, key=lambda trace: trace.trace_id)),
        _context_digest(board, pcbnew_module, vias, tuple(layers)),
        net_classes.classes,
        net_classes.memberships,
        net_classes.digest,
        net_classes.error,
        differential_pairs.pairs,
        differential_pairs.error,
        features,
        _board_bounds(board),
    )

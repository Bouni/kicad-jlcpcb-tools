"""Build impedance's immutable board records from what the board backend read."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from .model import BoardSnapshot, CopperFeature, Trace
from .net_metadata import netclass_context, pairing_context
from .project_context import project_context_records
from .render_context import CONTEXT_POLICY_VERSION, unplotted_layers

if TYPE_CHECKING:
    from ..kicad_backend import BoardOutput, CopperFacts, CopperLand, CopperTrack

Point = tuple[int, int]


class BoardSnapshotError(RuntimeError):
    """Report board geometry impedance cannot use."""


@dataclass(frozen=True)
class SnapshotSource:
    """Everything a snapshot is built from, as it was at one read.

    Equal sources give equal snapshots, so comparing a fresh one shows whether
    a snapshot is still current.
    """

    facts: "CopperFacts"
    project_records: tuple[str, ...]
    variant: Optional[str] = None  # the output variant, "" being Default


def arc_needs_outline(arc: "CopperTrack", lands: Sequence["CopperLand"]) -> bool:
    """Require stroke proof only when a same-net land could contain both ends."""
    for land in lands:
        if land.layer != arc.layer or land.net != arc.net:
            continue
        if land.shape == "polygon":
            points = tuple(point for polygon in land.polygons for point in polygon[0])
            bounds = (
                min(x for x, _ in points),
                min(y for _, y in points),
                max(x for x, _ in points),
                max(y for _, y in points),
            )
        else:
            # A rotation-independent enclosing square is sufficient to reject
            # remote arcs cheaply. It never authorizes excluding any copper.
            radius = math.ceil(math.hypot(*land.size_nm) / 2)
            x, y = land.center_nm
            bounds = (x - radius, y - radius, x + radius, y + radius)
        if all(
            bounds[0] - 1 <= x <= bounds[2] + 1 and bounds[1] - 1 <= y <= bounds[3] + 1
            for x, y in (arc.start_nm, arc.end_nm)
        ):
            return True
    return False


def read_source(
    output: "BoardOutput",
    board_path: str,
    variant: Optional[str],
    guard: Callable[[], None],
) -> SnapshotSource:
    """Read a board and the project files beside ``board_path`` for a snapshot.

    A board that was never saved, whose path is "", has no project files.
    ``variant`` is the output variant an approval of the snapshot will be for,
    or None for the open board itself. ``guard`` goes to the backend's own
    reads, since the caller can lose the board during them.
    """
    layers = output.layers(guard).enabled
    copper = tuple(layer.name for layer in layers if layer.name.endswith(".Cu"))
    facts = output.copper_facts(unplotted_layers(copper), arc_needs_outline, guard)
    project = project_context_records(Path(board_path)) if board_path else ()
    return SnapshotSource(facts, project, variant)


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


def _digest(data: Any) -> str:
    """Hash JSON-able data for an identity or a comparison."""
    return hashlib.sha256(
        json.dumps(data, ensure_ascii=True).encode("ascii")
    ).hexdigest()


def _geometry_id(data: tuple[Any, ...]) -> str:
    """Identify an item KiCad gives no UUID by its exact geometry."""
    serialized = json.dumps(data, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(serialized.encode("ascii")).hexdigest()


def _trace(track: "CopperTrack") -> Trace:
    """Sample a track's centerline and identify it."""
    points = (
        (track.start_nm, track.end_nm)
        if track.arc_mid_nm is None
        else sample_arc(track.start_nm, track.arc_mid_nm, track.end_nm, track.width_nm)
    )
    return Trace(
        track.uuid or _geometry_id((track.layer, track.net, track.width_nm, points)),
        track.layer,
        track.net,
        track.width_nm,
        points,
        is_native_arc=track.arc_mid_nm is not None,
        copper_polygons=track.outline,
        native_arc_midpoint=track.arc_mid_nm,
        native_arc_center=track.arc_center_nm,
        native_arc_radius_nm=track.arc_radius_nm,
    )


def _feature(land: "CopperLand") -> CopperFeature:
    """Identify one land; an item has the same UUID on every layer."""
    width, height = land.size_nm
    if land.uuid:
        feature_id = f"{land.uuid}:{land.layer}"
    elif land.kind == "via":
        feature_id = _geometry_id(("via", land.layer, land.net, width, land.center_nm))
    else:
        feature_id = _geometry_id(
            (
                land.kind,
                land.layer,
                land.net,
                land.shape,
                width,
                height,
                land.center_nm,
                land.rotation_deg,
                land.corner_radius_nm,
                land.polygons,
            )
        )
    return CopperFeature(
        feature_id=feature_id,
        net=land.net,
        layer=land.layer,
        kind=land.kind,
        shape=land.shape,
        center=land.center_nm,
        size_x_nm=width,
        size_y_nm=height,
        rotation_deg=land.rotation_deg,
        corner_radius_nm=land.corner_radius_nm,
        polygons=land.polygons,
        footprint_id=land.footprint_uuid,
        pad_number=land.pad_number,
    )


def _output_digest(digest: str, variant: Optional[str]) -> str:
    """Bind a digest to an output, as two variants can look the same."""
    return digest if variant is None else _digest((digest, variant))


def _context_digest(source: SnapshotSource) -> str:
    """Hash what the board shows around its copper, and its project's rules."""
    digest = _digest(
        sorted(
            (
                f"render-context:version:{CONTEXT_POLICY_VERSION}",
                *source.facts.context_records,
                *source.project_records,
            )
        )
    )
    return _output_digest(digest, source.variant)


def build_snapshot(source: SnapshotSource) -> BoardSnapshot:
    """Build the immutable board state that matching and review work on."""
    facts = source.facts
    traces = tuple(
        sorted(
            (_trace(track) for track in facts.tracks), key=lambda trace: trace.trace_id
        )
    )
    routed = [track.net for track in facts.tracks]
    net_classes = netclass_context(facts.net_classes, routed)
    differential_pairs = pairing_context(facts.coupled_nets, routed)
    return BoardSnapshot(
        facts.copper_layers,
        traces,
        _context_digest(source),
        net_classes.classes,
        net_classes.memberships,
        net_classes.digest,
        net_classes.error,
        differential_pairs.pairs,
        differential_pairs.error,
        tuple(
            sorted(
                (_feature(land) for land in facts.lands),
                key=lambda feature: feature.feature_id,
            )
        ),
        facts.bounds_nm,
    )

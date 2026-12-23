"""Copy actionable locations for copper zones that contain no filled copper."""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from .kicad_backend import EmptyZone

Point = tuple[int, int]
Contour = tuple[Point, ...]
Bounds = tuple[int, int, int, int]


@dataclass(frozen=True)
class EmptyCopperZone:
    """Retain one empty zone layer without owning any native board objects."""

    zone_id: str
    net_name: str
    layer: str  # KiCad's own name for it, which the user cannot change
    layer_name: str
    contours: tuple[Contour, ...]
    geometry_error: str = ""
    position: Optional[Point] = None  # noqa: UP045
    is_teardrop: Optional[bool] = None  # noqa: UP045
    zone_name: str = ""
    is_filled: Optional[bool] = None  # noqa: UP045
    needs_refill: Optional[bool] = None  # noqa: UP045
    refill_performed: Optional[bool] = None  # noqa: UP045

    @property
    def is_informational_teardrop(self) -> bool:
        """Log readable, filled, unflagged generated teardrops without prompting."""
        return (
            self.is_teardrop is True
            and self.is_filled is True
            and self.needs_refill is False
            and not self.geometry_error
        )

    @property
    def label(self) -> str:
        """Keep the established net/layer wording for logs and export findings."""
        return f"{self.net_name or 'no net'} on {self.layer_name}"

    @property
    def diagnostic_label(self) -> str:
        """Identify generated copper only when the native zone type is known."""
        if self.is_teardrop is True:
            return f"{self.label} — generated teardrop"
        if self.is_teardrop is False:
            return f"{self.label} — copper zone"
        return self.label

    @property
    def identity_text(self) -> str:
        """Distinguish same-net, same-layer items using their full copied identity."""
        identity = f"Zone ID: {self.zone_id}"
        return (
            f"Zone name: {self.zone_name}; {identity}" if self.zone_name else identity
        )

    @property
    def bounds(self) -> Optional[Bounds]:  # noqa: UP045
        """Return board-coordinate extents of all intended boundaries."""
        points = [point for contour in self.contours for point in contour]
        if not points:
            return None
        xs, ys = zip(*points)
        return min(xs), min(ys), max(xs), max(ys)

    @property
    def location_text(self) -> str:
        """Show absolute board XY in millimetres, including unavailable geometry."""
        # KiCad's PCB internal units are nanometres, independent of editor units.
        bounds = self.bounds
        if bounds is not None:
            left, top, right, bottom = (coordinate / 1_000_000 for coordinate in bounds)
            return (
                f"Board X {left:.3f} to {right:.3f} mm, Y {top:.3f} to {bottom:.3f} mm"
            )
        if self.position is not None:
            x, y = (coordinate / 1_000_000 for coordinate in self.position)
            return f"Board X {x:.3f} mm, Y {y:.3f} mm"
        return "Board location unavailable"

    @property
    def dimensions_text(self) -> str:
        """Show physical boundary size independently of preview magnification."""
        bounds = self.bounds
        if self.geometry_error or bounds is None:
            return "Outline dimensions: unavailable"
        left, top, right, bottom = bounds
        width, height = (right - left) / 1_000_000, (bottom - top) / 1_000_000
        return f"Outline dimensions: {width:.3f} × {height:.3f} mm"

    @property
    def fill_status_text(self) -> str:
        """Separate missing per-layer polygons from operation and zone fill flags."""
        if self.refill_performed is True:
            result = (
                f"No filled copper remains on {self.layer_name} after this "
                "operation's successful refill."
            )
        else:
            result = (
                f"No filled copper is present on {self.layer_name} "
                "in the inspected fill data. "
            )
            result += (
                "Refilling is disabled for this operation."
                if self.refill_performed is False
                else "Refill status for this operation is unknown."
            )
        filled = "fill status unknown"
        if self.is_filled is not None:
            filled = "filled" if self.is_filled else "not filled"
        refill = "refill requirement unknown"
        if self.needs_refill is not None:
            refill = "refill required" if self.needs_refill else "refill not required"
        return f"{result} Native zone state: {filled}; {refill} (zone-level flags)."


def empty_copper_zones(
    zones: Iterable["EmptyZone"],
    *,
    refill_performed: Optional[bool] = None,  # noqa: UP045
) -> list[EmptyCopperZone]:
    """List each copper layer a zone left empty, in the backend's order.

    ``refill_performed`` says whether this operation filled the zones first.
    """
    return [
        EmptyCopperZone(
            zone_id=zone.uuid,
            net_name=zone.net,
            layer=layer.name,
            layer_name=layer.user_name,
            contours=zone.contours_nm,
            geometry_error=(
                f"Zone outline unavailable: {zone.outline_error}"
                if zone.outline_error
                else ""
            ),
            position=zone.position_nm,
            is_teardrop=zone.is_teardrop,
            zone_name=zone.name,
            is_filled=zone.is_filled,
            needs_refill=zone.needs_refill,
            refill_performed=refill_performed,
        )
        for zone in zones
        for layer in zone.empty_layers
    ]

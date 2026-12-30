"""Fill a board's copper zones and find those left without copper."""

from collections.abc import Iterator
from itertools import chain
from typing import Any, Optional

from .. import BackendError
from ..records import EmptyZone
from .read import board_layer

_Point = tuple[int, int]
_Contour = tuple[_Point, ...]


def refill_zones(board: Any, pcbnew: Any) -> None:
    """Fill every zone again and redraw the board, even one KiCad left half filled."""
    try:
        if pcbnew.ZONE_FILLER(board).Fill(board.Zones()) is False:
            raise BackendError("Copper zone filling failed. Refill zones and retry.")
    finally:
        pcbnew.Refresh()


def _copper_zones(board: Any) -> Iterator[Any]:
    """Yield the zones that can hold copper, those of footprints last.

    Rule areas and zones on technical layers hold none.
    """
    footprints = (footprint.Zones() for footprint in board.GetFootprints())
    for zone in chain(board.Zones(), chain.from_iterable(footprints)):
        if zone.IsOnCopperLayer() and not zone.GetIsRuleArea():
            yield zone


def zones_filled(board: Any) -> bool:
    """Return whether every copper zone is filled, and none marked to be again."""
    return all(
        zone.IsFilled() and not zone.NeedRefill() for zone in _copper_zones(board)
    )


def refill_marked(board: Any) -> bool:
    """Return whether KiCad has marked a copper zone to be filled again."""
    return any(zone.NeedRefill() for zone in _copper_zones(board))


def mark_refill(copy: Any) -> None:
    """Mark every copper zone of a copy to be filled again."""
    for zone in _copper_zones(copy):
        zone.SetNeedRefill(True)


def _copy_point(point: Any) -> _Point:
    """Reject unavailable coordinates instead of fabricating a fallback origin."""
    x, y = point.x, point.y
    if not isinstance(x, int) or not isinstance(y, int):
        raise TypeError("Zone outline coordinates are unavailable")
    return int(x), int(y)


def _copy_contour(chain: Any) -> _Contour:
    """Copy a native line chain while checking it describes a usable boundary."""
    contour = tuple(
        _copy_point(chain.CPoint(index)) for index in range(chain.PointCount())
    )
    if len(set(contour)) < 3:
        raise ValueError("Zone outline has fewer than three distinct boundary points")
    return contour


def _copy_outline(zone: Any) -> tuple[_Contour, ...]:
    """Copy every outer contour and hole; do not rely on the absent filled shape."""
    outline = zone.Outline()
    contours = []
    for index in range(outline.OutlineCount()):
        contours.append(_copy_contour(outline.COutline(index)))
        for hole in range(outline.HoleCount(index)):
            contours.append(_copy_contour(outline.CHole(index, hole)))
    if not contours:
        raise ValueError("Zone outline has no boundary points")
    return tuple(contours)


def _zone_identity(zone: Any, index: int) -> str:
    """Retain native identity, or distinguish pours in this transient board snapshot."""
    try:
        identity = zone.m_Uuid.AsString()
        if isinstance(identity, str) and identity:
            return identity
    except Exception:
        pass
    return f"zone-{index + 1}"


def _optional_flag(zone: Any, getter: str) -> Optional[bool]:  # noqa: UP045
    """Copy native booleans without treating unavailable bindings as truthy."""
    try:
        value = getattr(zone, getter)()
    except Exception:
        return None
    if type(value) in (bool, int) and value in (0, 1):
        return bool(value)
    return None


def _zone_name(zone: Any) -> str:
    """Read optional naming metadata without inventing names for older bindings."""
    try:
        value = zone.GetZoneName()
        return value if isinstance(value, str) else ""
    except Exception:
        return ""


def _zone_position(zone: Any) -> Optional[_Point]:  # noqa: UP045
    """Capture actual native XY when an outline cannot be shown."""
    try:
        outline = zone.Outline()
        # ZONE::GetPosition returns a synthetic (0, 0) for absent vertices.
        if outline.OutlineCount() == 0 or outline.TotalVertices() == 0:
            return None
    except Exception:
        # A failing outline binding may still expose its actual first corner.
        pass
    try:
        return _copy_point(zone.GetPosition())
    except Exception:
        return None


def read_empty_zones(board: Any, pcbnew: Any) -> tuple[EmptyZone, ...]:
    """Find the zones with an empty copper layer, in board order.

    Only their outlines are copied, since a board can have thousands of
    filled zones.
    """
    empty = []
    for index, zone in enumerate(board.Zones()):
        # Rule areas are keepouts and technical-layer zones are graphics.
        if zone.GetIsRuleArea():
            continue
        layers = [
            layer
            for layer in zone.GetLayerSet().Seq()
            if pcbnew.IsCopperLayer(layer)
            and zone.GetFilledPolysList(layer).Area() <= 0
        ]
        if not layers:
            continue
        outline_error = ""
        try:
            contours = _copy_outline(zone)
        except Exception as error:
            # Location failure must never hide the underlying missing copper.
            contours = ()
            outline_error = str(error) or type(error).__name__
        empty.append(
            EmptyZone(
                uuid=_zone_identity(zone, index),
                name=_zone_name(zone),
                net=str(zone.GetNetname()),
                empty_layers=tuple(board_layer(board, layer) for layer in layers),
                contours_nm=contours,
                outline_error=outline_error,
                position_nm=_zone_position(zone) if not contours else None,
                is_teardrop=_optional_flag(zone, "IsTeardropArea"),
                is_filled=_optional_flag(zone, "IsFilled"),
                needs_refill=_optional_flag(zone, "NeedRefill"),
            )
        )
    return tuple(empty)

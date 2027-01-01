"""Describe a board once and build it in each backend under test.

A contract test describes footprints with ``Part``, and the board's design
variants with ``Variants``; a builder returns a ``Board``: a backend holding
those footprints, a way to close the board as its editor would, and a way
to make one footprint's writes fail.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
import math
from types import SimpleNamespace
from typing import Any, Optional

MM = 1_000_000  # KiCad's nanometres in a millimetre


@dataclass(frozen=True)
class PadSpec:
    """A pad by number and kind, and where it sits in its footprint (mm, degrees)."""

    number: str
    kind: str = "smd"
    at: tuple[float, float] = (0.0, 0.0)
    size: tuple[float, float] = (1.0, 1.0)
    angle: float = 0.0
    pin_function: str = ""


@dataclass(frozen=True)
class RecordSpec:
    """A footprint's record for a design variant.

    It holds the text of each field the variant overrides, and the variant's
    own flags.
    """

    variant: str
    fields: tuple[tuple[str, str], ...] = ()
    dnp: bool = False
    exclude_from_bom: bool = False
    exclude_from_pos: bool = False


@dataclass(frozen=True)
class Variants:
    """The board's design variants after Default, and the editor's current one.

    ``defined`` gives each variant as (name, description).
    """

    defined: tuple[tuple[str, str], ...] = ()
    current: str = ""


@dataclass(frozen=True)
class Part:
    """One footprint as a test describes it."""

    reference: str
    value: str = "10k"
    footprint: str = "Lib:R_0603"
    fields: tuple[tuple[str, str], ...] = ()
    hidden: tuple[str, ...] = ()
    dnp: bool = False
    exclude_from_bom: bool = False
    exclude_from_pos: bool = False
    side: str = "top"
    pads: tuple[PadSpec, ...] = ()
    uuid_of: str = ""  # share the UUID of the first part with this reference
    at: tuple[float, float] = (0.0, 0.0)  # the anchor on the board, mm
    angle: float = 0.0  # degrees
    courtyard: tuple[float, ...] = ()  # x0, y0, x1, y1 of a rectangle, footprint frame
    courtyard_stroke: float = 0.05
    records: tuple[RecordSpec, ...] = ()  # its records for design variants


def board_point(part: Part, point: tuple[float, float]) -> tuple[int, int]:
    """Return where KiCad puts a top-side footprint-frame point (mm) on the board (nm).

    A footprint's angle turns it counter-clockwise on KiCad's Y-down canvas,
    then its anchor moves it.
    """
    theta = math.radians(part.angle)
    x, y = point
    turned_x = x * math.cos(theta) + y * math.sin(theta)
    turned_y = y * math.cos(theta) - x * math.sin(theta)
    return round((part.at[0] + turned_x) * MM), round((part.at[1] + turned_y) * MM)


def courtyard_box(part: Part) -> tuple[int, int, int, int]:
    """Return a top-side part's courtyard rectangle on the board, stroke included (nm).

    Two opposite corners span the box while the part is turned by quarter turns,
    the only turns these tests make.
    """
    x0, y0, x1, y1 = part.courtyard
    corners = [board_point(part, corner) for corner in ((x0, y0), (x1, y1))]
    half = round(part.courtyard_stroke * MM / 2)
    xs, ys = [x for x, _ in corners], [y for _, y in corners]
    return min(xs) - half, min(ys) - half, max(xs) + half, max(ys) + half


def uuid_owner(parts: Sequence[Part], index: int) -> int:
    """Return the index of the part whose UUID this part has."""
    reference = parts[index].uuid_of
    if not reference:
        return index
    return next(i for i, part in enumerate(parts) if part.reference == reference)


@dataclass(frozen=True)
class ZoneSpec:
    """A copper zone with no net, whose outline is one square (mm).

    KiCad drops copper narrower than a zone's minimum width, so a refill
    leaves a small enough zone empty.
    """

    name: str
    at: tuple[float, float]
    size: float
    layers: tuple[str, ...] = ("F.Cu",)

    @property
    def outline(self) -> tuple[tuple[int, int], ...]:
        """Return the corners in the order they are drawn (nm)."""
        x, y = self.at
        far_x, far_y = x + self.size, y + self.size
        corners = ((x, y), (far_x, y), (far_x, far_y), (x, far_y))
        return tuple((round(cx * MM), round(cy * MM)) for cx, cy in corners)


@dataclass(frozen=True)
class TrackSpec:
    """A track on one copper layer, or an arc for one with a middle (mm)."""

    net: str
    start: tuple[float, float]
    end: tuple[float, float]
    middle: Optional[tuple[float, float]] = None  # noqa: UP045
    width: float = 0.2
    layer: str = "F.Cu"


@dataclass(frozen=True)
class ViaSpec:
    """A via through the whole board (mm)."""

    net: str
    at: tuple[float, float]
    size: float = 0.6


def point_nm(point: tuple[float, float]) -> tuple[int, int]:
    """Return a point of a spec as KiCad holds it."""
    return round(point[0] * MM), round(point[1] * MM)


ZONE_MIN_WIDTH = 0.25  # mm; a narrower zone holds no copper


@dataclass
class Board:
    """A backend holding the described parts, and how to close its board.

    ``fail_writes(reference, restore)`` makes writes to that footprint change
    it and then fail, as a KiCad setter can; with ``restore=False`` putting
    it back fails too. ``delete(key)`` deletes the footprint with that key,
    and ``move_first(key)`` puts it first on the board, as KiCad's
    ``BOARD.Add`` adds a footprint. ``set_aux_origin(x, y)`` moves the drill
    and place file origin (nm). ``set_layers(count, names)`` gives the board
    that many copper layers and names layers, by KiCad's names. ``add_zone``
    adds a zone that has not been filled, and ``mark_zones()`` marks all of them
    to be filled again, as KiCad does after an edit. ``add_track`` and ``add_via`` add
    copper, a via with a land on each copper layer, ``add_text(text, layer)`` a
    text, and ``add_net_class(name)`` a net class no net has. ``selected()``
    returns the keys of the footprints selected in the editor, in board order.

    The rest says what the backend's KiCad holds: the fields every footprint
    has, in order, whether a footprint has a DNP flag, whether it keeps two
    fields with one name, whether a field other than Reference and Value
    can be shown, whether the fields after the built-in ones are sorted by
    name, whether an edit may set Reference, whether the layers of a board
    copy can be plotted, and whether a pad can have a land of its own on each
    copper layer. The SWIG builder takes them from its KiCad's dialect; the
    defaults, KiCad 10's, are the fake's.
    """

    backend: Any
    close: Callable[[], None]
    fail_writes: Callable[..., None]
    delete: Callable[[str], None]
    move_first: Callable[[str], None]
    set_aux_origin: Callable[[int, int], None]
    set_layers: Callable[[int, dict[str, str]], None]
    add_zone: Callable[[ZoneSpec], None]
    mark_zones: Callable[[], None]
    add_track: Callable[[TrackSpec], None]
    add_via: Callable[[ViaSpec], None]
    add_text: Callable[[str, str], None]
    add_net_class: Callable[[str], None]
    selected: Callable[[], list[str]]
    holds_variants: bool = True
    builtin_fields: tuple[str, ...] = ("Reference", "Value", "Datasheet", "Description")
    holds_dnp: bool = True
    keeps_repeated_fields: bool = True
    shows_fields: bool = True
    sorts_fields: bool = False
    edits_reference: bool = True
    layer_plots: bool = True
    padstacks: bool = True


def fake_board(
    modules: SimpleNamespace,
    parts: Sequence[Part],
    _request: Any,
    variants: Variants = Variants(),
) -> Board:
    """Hold the parts in memory, placed as KiCad places a top-side footprint."""
    fake = modules.fake
    keys = modules.api.footprint_keys(
        f"uuid-{uuid_owner(parts, index)}" for index in range(len(parts))
    )
    backend = fake.FakeBackend(
        (
            fake.component(
                part.reference,
                uuid=f"uuid-{uuid_owner(parts, index)}",
                value=part.value,
                footprint=part.footprint,
                fields=part.fields,
                hidden=part.hidden,
                dnp=part.dnp,
                exclude_from_bom=part.exclude_from_bom,
                exclude_from_pos=part.exclude_from_pos,
                side=part.side,
                position_nm=board_point(part, (0.0, 0.0)),
                orientation_deg=part.angle,
                pads=[
                    fake.pad(
                        pad.kind,
                        number=pad.number,
                        position_nm=board_point(part, pad.at),
                        size_nm=(round(pad.size[0] * MM), round(pad.size[1] * MM)),
                        orientation_deg=pad.angle + part.angle,
                        pin_function=pad.pin_function,
                    )
                    for pad in part.pads
                ],
                courtyard=[
                    modules.records.CourtyardShape(
                        courtyard_box(part), round(part.courtyard_stroke * MM)
                    )
                ]
                if part.courtyard
                else [],
            )
            for index, part in enumerate(parts)
        ),
        variants=[
            modules.records.VariantDefinition(name, name, description)
            for name, description in variants.defined
        ],
        records={
            (keys[index], record.variant): fake.VariantRecord(
                dict(record.fields),
                record.dnp,
                record.exclude_from_bom,
                record.exclude_from_pos,
            )
            for index, part in enumerate(parts)
            for record in part.records
        },
        current_variant=variants.current,
    )

    def close() -> None:
        backend.board = None

    def fail_writes(reference: str, restore: bool = True) -> None:
        (key,) = (
            c.key for c in backend.snapshot().components if c.reference == reference
        )
        backend.fail_writes.add(key)
        if not restore:
            backend.fail_restores.add(key)

    def place(key: str) -> int:
        keys = modules.api.footprint_keys(c.uuid for c in backend.components)
        return keys.index(key)

    def delete(key: str) -> None:
        components = list(backend.components)
        del components[place(key)]
        backend.components = tuple(components)

    def move_first(key: str) -> None:
        components = list(backend.components)
        components.insert(0, components.pop(place(key)))
        backend.components = tuple(components)

    def set_aux_origin(x: int, y: int) -> None:
        backend.aux_origin_nm = (x, y)

    def set_layers(copper_count: int, names: dict[str, str]) -> None:
        backend.board_layers = fake.board_layers(copper_count, names)
        enabled = [layer.name for layer in backend.board_layers.enabled]
        copper = tuple(name for name in enabled if name.endswith(".Cu"))
        backend.copper = replace(backend.copper, copper_layers=copper)

    def add_zone(spec: ZoneSpec) -> None:
        names = {layer.name: layer for layer in backend.board_layers.enabled}
        zone = modules.records.EmptyZone(
            uuid=f"zone-{spec.name}",
            name=spec.name,
            net="",
            empty_layers=tuple(names[layer] for layer in spec.layers),
            contours_nm=(spec.outline,),
            is_teardrop=False,
            is_filled=False,
            needs_refill=False,
        )
        backend.zones += (zone,)
        if spec.size < ZONE_MIN_WIDTH:
            backend.unfillable.add(zone.uuid)

    def mark_zones() -> None:
        backend.zones = tuple(replace(z, needs_refill=True) for z in backend.zones)

    def add_track(spec: TrackSpec) -> None:
        track = modules.records.CopperTrack(
            f"track-{len(backend.copper.tracks)}",
            spec.layer,
            spec.net,
            round(spec.width * MM),
            point_nm(spec.start),
            point_nm(spec.end),
        )
        if spec.middle:
            corners = (track.start_nm, point_nm(spec.middle), track.end_nm)
            track = replace(track, arc_mid_nm=corners[1], outline=((corners,),))
        tracks = (*backend.copper.tracks, track)
        backend.copper = replace(backend.copper, tracks=tracks)

    def add_via(spec: ViaSpec) -> None:
        names = [layer.name for layer in backend.board_layers.enabled]
        copper = tuple(name for name in names if name.endswith(".Cu"))
        size = round(spec.size * MM)
        lands = tuple(
            modules.records.CopperLand(
                f"via-{len(backend.copper.lands)}",
                "via",
                layer,
                spec.net,
                "circle",
                point_nm(spec.at),
                (size, size),
            )
            for layer in copper
        )
        backend.copper = replace(backend.copper, lands=backend.copper.lands + lands)

    def add_text(text: str, layer: str) -> None:
        record = f"{layer}: {text}"
        records = (*backend.copper.context_records, record)
        backend.context_layers[record] = frozenset({layer})
        backend.copper = replace(backend.copper, context_records=records)

    def add_net_class(name: str) -> None:
        classes = backend.copper.net_classes
        settings = modules.records.NetClassSettings(0, (), None)
        definitions = (*classes.definitions, (name, settings))
        classes = replace(classes, definitions=definitions)
        backend.copper = replace(backend.copper, net_classes=classes)

    def selected() -> list[str]:
        components = backend.snapshot().components
        return [c.key for c in components if c.key in backend.selected]

    return Board(
        backend,
        close,
        fail_writes,
        delete,
        move_first,
        set_aux_origin,
        set_layers,
        add_zone,
        mark_zones,
        add_track,
        add_via,
        add_text,
        add_net_class,
        selected,
    )

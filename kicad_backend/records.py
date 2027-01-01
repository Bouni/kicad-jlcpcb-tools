"""Immutable facts about the open board, the same whichever backend read them.

Records hold KiCad's raw facts only, and only the facts the plugin reads:
field text and visibility and the assembly flags in each design variant,
the side, and where KiCad has each footprint, its pads and its courtyard on
the board. Interpreting
them (assignment aliases, LCSC numbers, a pad's place within its footprint)
is the job of shared code.

Lengths are KiCad's own integer nanometres and angles degrees, both as KiCad
reports them on the board: a footprint's placement is not taken off its pads,
and a bottom-side footprint's pads and courtyard stay mirrored, as KiCad
stores them.
"""

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
import hashlib
import json
from types import MappingProxyType
from typing import Any, Optional


def _digest(content: Any) -> str:
    """Digest JSON-able content the one way every revision here is digested."""
    encoded = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class BoardInfo:
    """The open board."""

    board_token: str  # identity of this open board; changes when another opens
    file_name: str  # absolute .kicad_pcb path
    has_variants: bool = False  # whether it has design variants besides Default


@dataclass(frozen=True)
class Capabilities:
    """What the running KiCad can do for the plugin, whichever board is open."""

    kicad_version: str  # as KiCad gives it: "10.0"
    layer_plots: bool  # whether a copy of the board can be made to plot its layers


@dataclass(frozen=True)
class BoardLayer:
    """A layer of the board."""

    name: str  # KiCad's own name for it: "F.Cu", "In1.Cu", "F.Silkscreen"
    user_name: str  # the board's name for it, KiCad's unless the user renamed it


@dataclass(frozen=True)
class BoardLayers:
    """The layers a board has."""

    # KiCad keeps B.Cu enabled on a board of one copper layer, so this is not
    # how many copper layers are enabled
    copper_count: int
    enabled: tuple[BoardLayer, ...]  # in KiCad's order


@dataclass(frozen=True)
class GerberLayer:
    """One layer to plot, and what to name its file."""

    layer: str  # as BoardLayer.name
    suffix: str  # ends the file's name, after the board's
    description: str  # what to call it in the log and in errors


@dataclass(frozen=True)
class GerberJob:
    """The layers to plot, in order, and what the user chooses to have on them."""

    layers: tuple[GerberLayer, ...]
    plot_values: bool
    plot_references: bool
    subtract_mask_from_silk: bool


@dataclass(frozen=True)
class EmptyZone:
    """A copper zone with no filled copper on one of its copper layers or more.

    A flag is None where KiCad did not give it.
    """

    uuid: str
    name: str  # "" for none
    net: str  # "" for none
    empty_layers: tuple[BoardLayer, ...]  # those without copper, in the zone's order
    # every outline the zone was drawn with, each followed by its holes
    contours_nm: tuple[tuple[tuple[int, int], ...], ...] = ()
    outline_error: str = ""  # why there are no contours
    position_nm: Optional[tuple[int, int]] = None  # its place, where there are none
    is_teardrop: Optional[bool] = None
    is_filled: Optional[bool] = None
    needs_refill: Optional[bool] = None


@dataclass(frozen=True)
class NetClassSettings:
    """What a net class sets, or what a net gets from all its classes."""

    priority: int
    # KiCad's name for each setting, in nanometres; None where it is not set
    constraints: tuple[tuple[str, Optional[int]], ...]
    tuning_profile: Optional[str]  # None on a KiCad whose classes have none


@dataclass(frozen=True)
class NetClassMembership:
    """The net classes KiCad resolved for one net."""

    net: str
    classes: tuple[str, ...]  # by name, sorted
    settings: NetClassSettings  # what the net gets from them together


@dataclass(frozen=True)
class NetClassFacts:
    """The board's net classes and every named net's, or why they can't be read."""

    # each class whose own settings KiCad gave, Default first; a class a net has
    # but that is missing here is known by name only
    definitions: tuple[tuple[str, NetClassSettings], ...] = ()
    memberships: tuple[NetClassMembership, ...] = ()
    error: str = ""


@dataclass(frozen=True)
class CoupledNets:
    """The nets KiCad pairs as differential, or why it can't say."""

    nets: tuple[str, ...] = ()  # every named net of the board
    pairs: tuple[tuple[str, str], ...] = ()  # each pair and its names sorted
    error: str = ""


# A filled shape: its outline, then its holes
CopperPolygon = tuple[tuple[tuple[int, int], ...], ...]


@dataclass(frozen=True)
class CopperTrack:
    """A track segment or an arc on one of the board's copper layers."""

    uuid: str  # "" for none
    layer: str  # KiCad's own name for it: "F.Cu"
    net: str  # "" for none
    width_nm: int
    start_nm: tuple[int, int]
    end_nm: tuple[int, int]
    # a point of an arc between its ends; None for a segment
    arc_mid_nm: Optional[tuple[int, int]] = None
    arc_center_nm: Optional[tuple[int, int]] = None  # None where KiCad gives none
    arc_radius_nm: Optional[float] = None  # likewise
    # all of an arc's copper lies in it, the round ends included; empty for a
    # segment, for an arc whose outline was not asked for, and where KiCad gave none
    outline: tuple[CopperPolygon, ...] = ()


@dataclass(frozen=True)
class CopperLand:
    """The copper of a via or a pad on one layer, where KiCad has it on the board.

    ``center_nm`` and ``rotation_deg`` are the land's own: a pad's offset and
    its footprint's angle are in them.
    """

    uuid: str  # the via's or the pad's, "" for none
    kind: str  # "via" | "pad"
    layer: str  # KiCad's own name for it: "F.Cu"
    net: str  # "" for none
    shape: str  # "circle" | "oval" | "rect" | "roundrect" | "polygon"
    center_nm: tuple[int, int]
    size_nm: tuple[int, int]  # its width and height, before its angle
    rotation_deg: float = 0.0
    corner_radius_nm: int = 0  # of a "roundrect"
    # a "polygon"'s shape on the board, which has no copper outside the pad's
    polygons: tuple[CopperPolygon, ...] = ()
    footprint_uuid: str = ""  # the pad's footprint's
    pad_number: str = ""


@dataclass(frozen=True)
class CopperFacts:
    """A board's copper, its nets' classes and what surrounds the copper.

    Two reads of a board that did not change in between are equal.
    """

    copper_layers: tuple[str, ...]  # by KiCad's own names, from top to bottom
    tracks: tuple[CopperTrack, ...] = ()  # in KiCad's order
    lands: tuple[CopperLand, ...] = ()  # likewise; none that KiCad can't describe
    # x0, y0, x1, y1 of the box around the board's edges, None for no edges
    bounds_nm: Optional[tuple[int, int, int, int]] = None
    net_classes: NetClassFacts = NetClassFacts()
    coupled_nets: CoupledNets = CoupledNets()
    # one text for each thing on the board around its tracks, and for its
    # settings; it changes when the thing does, and only its backend can read it
    context_records: tuple[str, ...] = ()


@dataclass(frozen=True)
class FieldRecord:
    """One footprint field."""

    name: str
    text: str
    visible: bool


@dataclass(frozen=True)
class PadRecord:
    """One footprint pad, where KiCad has it on the board."""

    kind: str  # "pth" | "smd" | "conn" | "npth"
    has_hole: bool
    number: str  # "" for an unnumbered pad
    position_nm: tuple[int, int]  # the pad's centre
    # its own width and height, before its angle; where its lands differ by
    # layer, the land on the copper of the footprint's own side
    size_nm: tuple[int, int]
    orientation_deg: float  # its angle on the board
    # "circle" | "rect" | "oval" | "trapezoid" | "roundrect" | "chamfered_rect"
    # | "custom", on the same land as the size; a custom pad's size is only its
    # anchor's
    shape: str
    pin_function: str  # the schematic pin's name KiCad stored, "" for none
    on_copper: bool  # False for an aperture on no copper layer, such as paste only
    # x0, y0, x1, y1 of the upright box KiCad draws around the pad on the board
    bbox_nm: tuple[int, int, int, int]


@dataclass(frozen=True)
class CourtyardShape:
    """One shape drawn on a footprint's courtyard layer."""

    # x0, y0, x1, y1 as KiCad reports the shape's box, its stroke included
    bbox_nm: tuple[int, int, int, int]
    stroke_nm: int  # the line's width


@dataclass(frozen=True)
class ComponentState:
    """A footprint's fields and assembly flags in one variant.

    A footprint can hold two fields with one name: KiCad's footprint dialog
    accepts a second, and the footprint keeps both until the board is
    reopened. Reopening keeps one field of each name, in the first one's
    place, with the last one's text and visibility. ``fields`` holds the
    fields as reopening leaves them; ``replaced_fields`` holds the ones it
    replaces, in the order it replaces them.

    In a design variant the fields and flags are the ones KiCad reports for
    that variant. ``overridden`` names the fields the variant gives text of
    its own; every other field shows the footprint's own text.
    ``own_record`` says the footprint holds a record for the variant: its
    flags are then the record's, even where they match the footprint's,
    and no longer follow them. A Default state overrides nothing and holds
    no record.

    Build states with ``component_state``.
    """

    fields: Mapping[str, FieldRecord]  # by name, as reopening the board leaves them
    dnp: bool
    exclude_from_bom: bool
    exclude_from_pos: bool
    replaced_fields: tuple[FieldRecord, ...] = ()
    overridden: frozenset[str] = frozenset()
    own_record: bool = False
    _revision: str = field(default="", init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        """Freeze the fields."""
        fields = dict(self.fields)
        if any(name != record.name for name, record in fields.items()):
            raise ValueError("Component fields must be keyed by their names")
        replaced = tuple(self.replaced_fields)
        if any(record.name not in fields for record in replaced):
            raise ValueError("A replaced field needs a later field of its name")
        overridden = frozenset(self.overridden)
        if not overridden <= fields.keys():
            raise ValueError("A variant overrides only fields its state holds")
        object.__setattr__(self, "fields", MappingProxyType(fields))
        object.__setattr__(self, "replaced_fields", replaced)
        object.__setattr__(self, "overridden", overridden)

    @property
    def revision(self) -> str:
        """Return the digest of this state; an edit quotes the one it was made from.

        It covers every field's name, text and visibility, the three flags,
        the replaced fields and, in a variant, the names it overrides and
        whether the footprint holds a record for it. A
        read that never quotes it never pays for it: it is computed when
        first asked for.
        """
        if not self._revision:
            content: tuple[Any, ...] = (
                [[r.name, r.text, r.visible] for r in self.fields.values()],
                [
                    bool(self.dnp),
                    bool(self.exclude_from_bom),
                    bool(self.exclude_from_pos),
                ],
                [[r.name, r.text, r.visible] for r in self.replaced_fields],
            )
            if self.overridden:
                content = (*content, sorted(self.overridden))
            if self.own_record:
                content = (*content, "own record")
            object.__setattr__(self, "_revision", _digest(content))
        return self._revision

    @property
    def duplicate_names(self) -> tuple[str, ...]:
        """Return each name more than one field holds, in the order each first repeats."""
        return tuple(dict.fromkeys(record.name for record in self.replaced_fields))


def component_state(
    fields: Iterable[FieldRecord],
    *,
    dnp: bool = False,
    exclude_from_bom: bool = False,
    exclude_from_pos: bool = False,
    overridden: Iterable[str] = (),
) -> ComponentState:
    """Build a state from fields in KiCad's order.

    A name that repeats resolves as KiCad resolves it on reopening the
    board: the later field replaces the earlier one in its place. The
    replaced fields are kept, so the state shows the name was repeated.
    ``overridden`` names the fields a design variant gives text of its own.
    """
    by_name: dict[str, FieldRecord] = {}
    replaced: list[FieldRecord] = []
    for record in fields:
        if record.name in by_name:
            replaced.append(by_name[record.name])
        by_name[record.name] = record
    return ComponentState(
        by_name,
        bool(dnp),
        bool(exclude_from_bom),
        bool(exclude_from_pos),
        tuple(replaced),
        frozenset(overridden),
    )


def variant_state(
    default: ComponentState,
    overrides: Mapping[str, str],
    *,
    dnp: bool,
    exclude_from_bom: bool,
    exclude_from_pos: bool,
    own_record: bool,
) -> ComponentState:
    """Build a footprint's state in a design variant, as KiCad resolves it.

    ``default`` is the footprint's own state and ``overrides`` the text the
    variant gives fields of its own. ``own_record`` says the footprint holds
    a record for the variant, whose flags are these. Each overridden field takes the
    variant's text in its own place and keeps its visibility; a field only
    the variant holds goes after the footprint's own, hidden, since the
    footprint has no field to show it by. Every other field shows the
    footprint's own. The flags are the variant's.
    """
    fields = {
        name: FieldRecord(name, overrides[name], held.visible)
        if name in overrides
        else held
        for name, held in default.fields.items()
    }
    for name in sorted(overrides):
        if name not in fields:
            fields[name] = FieldRecord(name, overrides[name], False)
    return ComponentState(
        fields,
        bool(dnp),
        bool(exclude_from_bom),
        bool(exclude_from_pos),
        default.replaced_fields,
        frozenset(overrides),
        bool(own_record),
    )


@dataclass(frozen=True)
class VariantRecord:
    """A footprint's record for one design variant, as KiCad keeps it.

    ``fields`` holds the text the variant gives fields of its own. Once a
    footprint has a record for a variant, the variant's flags are the
    record's own; without one, the variant shows the footprint's fields and
    flags.
    """

    fields: Mapping[str, str] = field(default_factory=dict)
    dnp: bool = False
    exclude_from_bom: bool = False
    exclude_from_pos: bool = False

    def __post_init__(self) -> None:
        """Hold the fields read-only, so a record cannot change once made."""
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))

    def state(self, default: ComponentState) -> ComponentState:
        """Return the footprint's state in the variant, ``default`` being its own."""
        return variant_state(
            default,
            self.fields,
            dnp=self.dnp,
            exclude_from_bom=self.exclude_from_bom,
            exclude_from_pos=self.exclude_from_pos,
            own_record=True,
        )


def variant_revision(revision: str, variant: str, state: ComponentState) -> str:
    """Return the digest an edit of a footprint in ``variant`` quotes.

    ``revision`` is the footprint's ``ComponentRecord.revision`` and
    ``state`` its state in the variant. Default ("") quotes ``revision``
    alone. A design variant's edit also quotes the variant's own state,
    which shows the footprint's own text wherever the variant overrides
    nothing, so a change to either makes the edit stale.
    """
    if not variant:
        return revision
    content = [revision, variant, state.revision]
    return _digest(content)


@dataclass(frozen=True)
class ComponentRecord:
    """One footprint: identity, placement, pads, courtyard and its state in each variant."""

    uuid: str
    reference: str
    footprint_lib_id: str  # "Lib:Name"
    schematic_path: str  # the symbol's KIID path as KiCad reports it
    side: str  # "top" | "bottom"
    position_nm: tuple[int, int]  # the footprint's anchor
    orientation_deg: float  # its angle on the board
    pads: tuple[PadRecord, ...]
    courtyard: tuple[CourtyardShape, ...]  # drawn on the courtyard layers, in order
    states: Mapping[str, ComponentState]  # "" is Default; one entry per variant
    key: str = ""  # unique in its snapshot; see footprint_keys
    uuid_count: int = 1  # footprints in its snapshot with its UUID, itself included

    def __post_init__(self) -> None:
        """Freeze the pads, courtyard and states; a footprint's key is its UUID by default."""
        object.__setattr__(self, "pads", tuple(self.pads))
        object.__setattr__(self, "courtyard", tuple(self.courtyard))
        object.__setattr__(self, "states", MappingProxyType(dict(self.states)))
        if not self.key:
            object.__setattr__(self, "key", self.uuid)

    @property
    def default(self) -> ComponentState:
        """Return the footprint's own state, which every variant starts from."""
        return self.states[""]

    @property
    def revision(self) -> str:
        """Return the digest an edit of it quotes; see ``footprint_revision``."""
        return footprint_revision(
            self.uuid,
            self.uuid_count,
            self.footprint_lib_id,
            self.schematic_path,
            self.side,
            self.default,
        )

    def variant_revision(self, variant: str) -> str:
        """Return the digest an edit of it in ``variant`` quotes; see ``variant_revision``."""
        return variant_revision(self.revision, variant, self.states[variant])


def footprint_revision(
    uuid: str,
    uuid_count: int,
    footprint_lib_id: str,
    schematic_path: str,
    side: str,
    state: ComponentState,
) -> str:
    """Digest a footprint as an edit of it is made from, and checked against.

    It covers the footprint's Default state (``ComponentState.revision``),
    its package, schematic symbol and side, its UUID and how many
    footprints share that UUID. A board file can give two footprints one
    UUID. No edit is written to either while they share it
    (``edits.check_unshared``); the count makes an edit made while they
    did stale once one is deleted, whichever the survivor is.
    """
    content = [uuid, uuid_count, footprint_lib_id, schematic_path, side, state.revision]
    return _digest(content)


def footprint_keys(uuids: Iterable[str]) -> list[str]:
    """Key footprints given in board order by their UUIDs, keeping each apart.

    KiCad gives every footprint its own UUID, but a board file can hold two
    footprints with one, and KiCad keeps both when it opens the file. The
    first footprint with a UUID is keyed by it; the nth is keyed by it with
    "#n". A UUID holds no "#", so no key is another footprint's UUID.
    """
    counts: dict[str, int] = {}
    keys = []
    for uuid in uuids:
        counts[uuid] = counts.get(uuid, 0) + 1
        keys.append(uuid if counts[uuid] == 1 else f"{uuid}#{counts[uuid]}")
    return keys


def keyed_components(components: Iterable[ComponentRecord]) -> list[ComponentRecord]:
    """Give footprints in board order their keys and their UUIDs' counts."""
    components = list(components)
    uuids = [component.uuid for component in components]
    counts = Counter(uuids)
    return [
        component
        if (component.key, component.uuid_count) == (key, counts[component.uuid])
        else replace(component, key=key, uuid_count=counts[component.uuid])
        for key, component in zip(footprint_keys(uuids), components)
    ]


@dataclass(frozen=True)
class ComponentEdit:
    """Changes to one footprint, made from the footprint as the caller read it.

    ``key`` is the footprint's key in the snapshot the edit was made from
    (see ``footprint_keys``), and ``based_on`` that footprint's
    ``ComponentRecord.variant_revision`` for the edit's ``variant``. A
    backend writes nothing once the footprint has changed since, nor to a
    footprint that shares its UUID. Names are KiCad's field and flag names.
    Which field holds an assignment, and whether it is shown, is decided by
    the caller; the backend only performs the operations it is given.

    An edit with a ``variant`` writes the footprint's record for that design
    variant: ``set_fields`` give the variant text of its own, ``use_base``
    names fields whose own text it drops, so they show the footprint's again,
    and ``flags`` set the variant's own. A variant holds no field visibility.
    Each operation is a sequence of (name, value) pairs, or of names for
    ``use_base``; a mapping or a bare string is refused, since it would be
    read one key or one letter at a time.
    """

    key: str
    based_on: str
    set_fields: tuple[tuple[str, str], ...] = ()
    field_visibility: tuple[tuple[str, bool], ...] = ()
    flags: tuple[tuple[str, bool], ...] = ()  # dnp, exclude_from_bom, exclude_from_pos
    variant: str = ""  # "" edits the footprint itself
    use_base: tuple[str, ...] = ()  # variants only: drop these fields' own text

    def __post_init__(self) -> None:
        """Hold every operation as a tuple, so an edit cannot change once made."""
        for name in ("set_fields", "field_visibility", "flags"):
            pairs = _sequence(getattr(self, name))
            if pairs is None or any(
                _sequence(pair) is None or len(pair) != 2 for pair in pairs
            ):
                raise TypeError(f"{name} takes a sequence of (name, value) pairs")
            object.__setattr__(self, name, tuple(tuple(pair) for pair in pairs))
        names = _sequence(self.use_base)
        if names is None or not all(isinstance(name, str) for name in names):
            raise TypeError("use_base takes a sequence of field names")
        object.__setattr__(self, "use_base", names)


def _sequence(given: Any) -> Optional[tuple[Any, ...]]:  # noqa: UP045
    """Return ``given`` as a tuple, or None for a string or a mapping.

    Either would otherwise be read one letter or one key at a time.
    """
    if isinstance(given, (str, Mapping)):
        return None
    return tuple(given)


def default_edit(component: ComponentRecord, **operations: Any) -> ComponentEdit:
    """Edit a footprint's own fields and flags, from the footprint as it was read."""
    return ComponentEdit(component.key, component.revision, **operations)


def variant_edit(
    component: ComponentRecord, variant: str, **operations: Any
) -> ComponentEdit:
    """Edit a footprint in ``variant``, "" for its own, from the footprint as it was read."""
    return ComponentEdit(
        component.key,
        component.variant_revision(variant),
        variant=variant,
        **operations,
    )


@dataclass(frozen=True)
class VariantDefinition:
    """Native canonical name plus its independent presentation strings."""

    name: str
    label: str
    description: str = ""


@dataclass(frozen=True)
class BoardSnapshot:
    """Every footprint of the open board, in every variant the snapshot holds.

    Components keep the order the backend reports them in. For KiCad that is
    the board's own footprint order, the order its reference lookups search.
    Each is keyed as ``footprint_keys`` keys it in that order, and counts
    the footprints sharing its UUID (``keyed_components``).
    """

    info: BoardInfo
    variants: tuple[VariantDefinition, ...]  # Default ("") first
    components: tuple[ComponentRecord, ...]
    # the drill and place file origin, which the placement file is measured from
    aux_origin_nm: tuple[int, int]
    current_variant: str = ""  # the editor's current variant, "" for Default

    _by_key: Mapping[str, ComponentRecord] = field(
        init=False, repr=False, compare=False
    )
    _by_reference: Mapping[str, tuple[ComponentRecord, ...]] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        """Reject an incomplete or ambiguous inventory, then index it."""
        variants = tuple(self.variants)
        components = tuple(self.components)
        names = [variant.name for variant in variants]
        if not names or names[0] != "" or len(set(names)) != len(names):
            raise ValueError("A snapshot lists Default first and each variant once")
        by_key: dict[str, ComponentRecord] = {}
        by_reference: dict[str, list[ComponentRecord]] = {}
        for component in keyed_components(components):
            if not component.uuid:
                raise ValueError("A snapshot requires a UUID for every footprint")
            if set(component.states) != set(names):
                raise ValueError(
                    f"Footprint {component.uuid} needs one state per variant"
                )
            by_key[component.key] = component
            by_reference.setdefault(component.reference, []).append(component)
        object.__setattr__(self, "variants", variants)
        object.__setattr__(self, "components", tuple(by_key.values()))
        object.__setattr__(self, "_by_key", MappingProxyType(by_key))
        object.__setattr__(
            self,
            "_by_reference",
            MappingProxyType(
                {ref: tuple(found) for ref, found in by_reference.items()}
            ),
        )

    def get(self, key: str) -> ComponentRecord:
        """Return the footprint with this key; KeyError when there is none."""
        return self._by_key[key]

    def by_reference(self, reference: str) -> tuple[ComponentRecord, ...]:
        """Return the footprints with this reference, in board order."""
        return self._by_reference.get(reference, ())

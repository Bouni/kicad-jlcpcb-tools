"""Immutable facts about the open board, the same whichever backend read them.

Records hold KiCad's raw facts only, and only the facts the plugin reads:
field text and visibility, the assembly flags, the side and the pads' kinds. Interpreting
them (assignment aliases, LCSC numbers) is the job of shared code.
"""

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
import hashlib
import json
from types import MappingProxyType
from typing import Any


@dataclass(frozen=True)
class BoardInfo:
    """The open board."""

    board_token: str  # identity of this open board; changes when another opens
    file_name: str  # absolute .kicad_pcb path


@dataclass(frozen=True)
class FieldRecord:
    """One footprint field."""

    name: str
    text: str
    visible: bool


@dataclass(frozen=True)
class PadRecord:
    """One footprint pad."""

    kind: str  # "pth" | "smd" | "conn" | "npth"
    has_hole: bool


@dataclass(frozen=True)
class ComponentState:
    """A footprint's fields and assembly flags in one variant.

    A footprint can hold two fields with one name: KiCad's footprint dialog
    accepts a second, and the footprint keeps both until the board is
    reopened. Reopening keeps one field of each name, in the first one's
    place, with the last one's text and visibility. ``fields`` holds the
    fields as reopening leaves them; ``replaced_fields`` holds the ones it
    replaces, in the order it replaces them.

    Build states with ``component_state``.
    """

    fields: Mapping[str, FieldRecord]  # by name, as reopening the board leaves them
    dnp: bool
    exclude_from_bom: bool
    exclude_from_pos: bool
    replaced_fields: tuple[FieldRecord, ...] = ()
    _revision: str = field(default="", init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        """Freeze the fields."""
        fields = dict(self.fields)
        if any(name != record.name for name, record in fields.items()):
            raise ValueError("Component fields must be keyed by their names")
        replaced = tuple(self.replaced_fields)
        if any(record.name not in fields for record in replaced):
            raise ValueError("A replaced field needs a later field of its name")
        object.__setattr__(self, "fields", MappingProxyType(fields))
        object.__setattr__(self, "replaced_fields", replaced)

    @property
    def revision(self) -> str:
        """Return the digest of this state; an edit quotes the one it was made from.

        It covers every field's name, text and visibility, the three flags
        and the replaced fields. A read that never quotes it never pays for
        it: it is computed when first asked for.
        """
        if not self._revision:
            content = (
                [[r.name, r.text, r.visible] for r in self.fields.values()],
                [
                    bool(self.dnp),
                    bool(self.exclude_from_bom),
                    bool(self.exclude_from_pos),
                ],
                [[r.name, r.text, r.visible] for r in self.replaced_fields],
            )
            encoded = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
            digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
            object.__setattr__(self, "_revision", digest)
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
) -> ComponentState:
    """Build a state from fields in KiCad's order.

    A name that repeats resolves as KiCad resolves it on reopening the
    board: the later field replaces the earlier one in its place. The
    replaced fields are kept, so the state shows the name was repeated.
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
    )


@dataclass(frozen=True)
class ComponentRecord:
    """One footprint: identity, side, pads and its state in each variant."""

    uuid: str
    reference: str
    footprint_lib_id: str  # "Lib:Name"
    schematic_path: str  # the symbol's KIID path as KiCad reports it
    side: str  # "top" | "bottom"
    pads: tuple[PadRecord, ...]
    states: Mapping[str, ComponentState]  # "" is Default; one entry per variant
    key: str = ""  # unique in its snapshot; see footprint_keys
    uuid_count: int = 1  # footprints in its snapshot with its UUID, itself included

    def __post_init__(self) -> None:
        """Freeze the pads and states; a footprint's key is its UUID by default."""
        object.__setattr__(self, "pads", tuple(self.pads))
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


def footprint_revision(
    uuid: str,
    uuid_count: int,
    footprint_lib_id: str,
    schematic_path: str,
    side: str,
    state: ComponentState,
) -> str:
    """Digest a footprint as an edit of it is made from, and checked against.

    It covers the footprint's Default state (``ComponentState.revision``)
    and what tells it from another footprint that comes to hold its key:
    its UUID, how many footprints share that UUID, its package, its
    schematic symbol and its side. A board file can give two footprints one
    UUID; deleting the first, or putting the second before it, hands the
    first's key to the second. Two that match in all of these differ in
    nothing a backend reads.
    """
    content = [uuid, uuid_count, footprint_lib_id, schematic_path, side, state.revision]
    encoded = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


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
    ``ComponentRecord.revision``. A backend writes nothing once the
    footprint has changed since, or another holds its key.
    Names are KiCad's field and flag names. Which field holds an assignment,
    and whether it is shown, is decided by the caller; the backend only
    performs the operations it is given.
    """

    key: str
    based_on: str
    set_fields: tuple[tuple[str, str], ...] = ()
    field_visibility: tuple[tuple[str, bool], ...] = ()
    flags: tuple[tuple[str, bool], ...] = ()  # exclude_from_bom, exclude_from_pos

    def __post_init__(self) -> None:
        """Hold every operation as a tuple, so an edit cannot change once made."""
        for name in ("set_fields", "field_visibility", "flags"):
            object.__setattr__(
                self, name, tuple(tuple(pair) for pair in getattr(self, name))
            )


def default_edit(component: ComponentRecord, **operations: Any) -> ComponentEdit:
    """Edit a footprint's own fields and flags, from the footprint as it was read."""
    return ComponentEdit(component.key, component.revision, **operations)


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

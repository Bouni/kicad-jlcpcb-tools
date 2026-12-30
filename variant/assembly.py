"""The variant matrix's view of the board: each footprint's assembly facts in every variant.

``assembly_snapshot`` reads them from a backend snapshot. It interprets
KiCad's facts as the plugin does: which fields hold a part number and the
number they resolve to, whether a part is included in the BOM, the
position file and the assembly, and the placement in millimetres. Each
footprint and variant carries the revision an edit of it quotes, so an
edit made from a view of the board is refused once that footprint, its
placement or its pads have changed.

``component_edit`` goes the other way: it turns a matrix edit into the
backend's edit of the fields and flags that hold it.
"""

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
import hashlib
import json
from types import MappingProxyType
from typing import Any, Union

from ..board_parts import (
    is_artwork,
    joint_facts,
    library_item_name,
    manufacturer_number,
    unread_number,
    value_text,
)
from ..kicad_backend.records import (
    BoardSnapshot,
    ComponentEdit,
    ComponentRecord,
    VariantDefinition,
    variant_edit,
)
from ..lcsc import is_lcsc_part, normalize_lcsc
from ..part_assignments import (
    ResolvedAssignment,
    assignment_names,
    is_assignment_alias,
    resolve_assignment,
)
from ..repeated_references import and_list

# What a matrix edit can change in a footprint, in one variant.
EDITABLE_FIELDS = ("value", "lcsc", "bom", "pos", "pop")
# Each inclusion the matrix shows, and the flag that excludes the part.
_EXCLUSIONS = {"bom": "exclude_from_bom", "pos": "exclude_from_pos", "pop": "dnp"}

FieldValue = Union[str, bool]


class NativeVariantError(RuntimeError):
    """Native state could not be read or changed safely."""


class StaleVariantTarget(NativeVariantError):
    """A captured board, component, or source revision is no longer current."""


@dataclass(frozen=True)
class VariantTarget:
    """Captured component/variant identity and its native source revision."""

    board_id: str
    board_token: str
    component_id: str
    variant_name: str
    source_revision: str


@dataclass(frozen=True)
class VariantEdit:
    """A finite explicit field update or request to restore field inheritance."""

    target: VariantTarget
    changes: tuple[tuple[str, FieldValue], ...] = ()
    use_base: tuple[str, ...] = ()


@dataclass(frozen=True)
class ComponentVariantState:
    """Effective assembly data and shared placement for one physical component."""

    component_id: str
    reference: str
    variant_name: str
    value: str
    lcsc: str
    assignment: ResolvedAssignment
    bom: bool
    pos: bool
    pop: bool
    footprint: str
    side: str
    pcb_angle: float
    x_mm: float
    y_mm: float
    pad_count: int
    has_tht: bool
    is_artwork: bool  # a drawing, with nothing to order or place in this variant
    unread_number: str  # part number text that names no part
    mpn: str
    source_revision: str
    footprint_field: str

    def row(self) -> dict[str, Any]:
        """Return its facts by the names the parts list's rows give them."""
        return {
            "reference": self.reference,
            "value": self.value,
            "footprint": library_item_name(self.footprint),
            "footprint_lib_id": self.footprint,
            "lcsc": self.lcsc,
            "exclude_from_bom": not self.bom,
            "exclude_from_pos": not self.pos,
            "is_dnp": not self.pop,
            "pad_count": self.pad_count,
            "has_tht": self.has_tht,
            "is_artwork": self.is_artwork,
            "unread_number": self.unread_number,
            "mpn": self.mpn,
            "side": "bottom" if self.side == "BOT" else "top",
            "position_nm": (
                round(self.x_mm * 1_000_000),
                round(self.y_mm * 1_000_000),
            ),
        }


@dataclass(frozen=True)
class BoardVariantSnapshot:
    """One complete, immutable board inventory across all native variants."""

    board_id: str
    board_token: str
    source_token: str
    variants: tuple[VariantDefinition, ...]
    components: tuple[ComponentVariantState, ...]
    inventory: tuple[str, ...]
    native_variant_name: str

    _index: Mapping[tuple[str, str], ComponentVariantState] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        """Index a complete native inventory once, rejecting ambiguous targets."""
        names = tuple(variant.name for variant in self.variants)
        if not names or names[0] != "" or len(set(names)) != len(names):
            raise NativeVariantError(
                "The complete native variant inventory is required"
            )
        if len(set(self.inventory)) != len(self.inventory) or not all(self.inventory):
            raise NativeVariantError("The native component inventory is ambiguous")
        index = {(s.component_id, s.variant_name): s for s in self.components}
        if len(index) != len(self.components) or set(index) != {
            (component, name) for component in self.inventory for name in names
        }:
            raise NativeVariantError("Read every component and variant together")
        if any(not s.source_revision for s in self.components):
            raise NativeVariantError("A native revision is missing")
        object.__setattr__(self, "_index", MappingProxyType(index))

    def get(self, component_id: str, variant_name: str) -> ComponentVariantState:
        """Return an exact target, rejecting missing or renamed components."""
        try:
            return self._index[(component_id, variant_name)]
        except KeyError:
            raise StaleVariantTarget(
                f"Component/variant is unavailable: {component_id}/{variant_name}"
            ) from None

    def for_variant(self, variant_name: str) -> tuple[ComponentVariantState, ...]:
        """Return one variant's complete physical inventory, including DNPs."""
        if variant_name not in {variant.name for variant in self.variants}:
            raise StaleVariantTarget(f"Variant is unavailable: {variant_name}")
        return tuple(
            self._index[(component, variant_name)] for component in self.inventory
        )

    def target(self, component_id: str, variant_name: str) -> VariantTarget:
        """Capture an edit target without relying on a visible row index."""
        state = self.get(component_id, variant_name)
        return VariantTarget(
            self.board_id,
            self.board_token,
            component_id,
            variant_name,
            state.source_revision,
        )


def _digest(value: Any) -> str:
    encoded = json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _check_unshared(board: BoardSnapshot) -> None:
    """Refuse a board where footprints share a UUID, naming them and the fix.

    The matrix tells footprints apart by UUID, which KiCad gives each
    footprint, though a board file can give two the same one. KiCad's
    Repair Board gives the later footprint a UUID of its own.
    """
    shared: dict[str, list[str]] = {}
    for component in board.components:
        if component.uuid_count > 1:
            shared.setdefault(component.uuid, []).append(
                component.reference or "a footprint with no reference"
            )
    if not shared:
        return
    groups = [and_list(references) for references in shared.values()]
    raise NativeVariantError(
        f"{groups[0]} share one UUID"
        + "".join(f", and so do {group}" for group in groups[1:])
        + ", so the variant matrix can't tell them apart. Run Tools → Repair "
        "Board in the PCB Editor, save, and reopen JLCPCB Tools."
    )


def _check_unrepeated(board: BoardSnapshot) -> None:
    """Refuse a board where a footprint holds its value or part number twice.

    KiCad's footprint dialog accepts a second field with a name the
    footprint already has. KiCad reads the first while the board is open and
    keeps the last when it is reopened, so neither is the footprint's value
    or part number for certain, and a write or a generated file could take
    either. The refusal names each such field and the fix.
    """
    repeated = [
        f'{component.reference} has more than one field named "{name}"'
        for component in board.components
        for name in component.default.duplicate_names
        if name == "Value" or is_assignment_alias(name)
    ]
    if repeated:
        raise NativeVariantError(
            "; ".join(repeated)
            + ". KiCad reads the first and keeps the last when the board is "
            "reopened, so the variant matrix can't tell which one the footprint "
            "holds. Remove the extra field from the footprint, save, and reopen "
            "JLCPCB Tools."
        )


def _state(
    component: ComponentRecord, name: str, fields: dict[str, str]
) -> ComponentVariantState:
    """Interpret one footprint in one variant; ``fields`` are its own, by name.

    Its revision is the backend's for the footprint in the variant, with the
    placement and pads the matrix shows: a part is chosen for those, so an
    edit made before the footprint moved, turned or changed its pads is
    stale. Another variant's state is not part of it.
    """
    state = component.states[name]
    overrides = {key: state.fields[key].text for key in state.overridden}
    assignment, lcsc = resolve_assignment(fields, overrides, name)
    value = overrides.get("Value", value_text(component))
    placement = (
        "BOT" if component.side == "bottom" else "TOP",
        component.orientation_deg,
        component.position_nm[0] / 1_000_000,
        component.position_nm[1] / 1_000_000,
        *joint_facts(component),
    )
    return ComponentVariantState(
        component.key,
        component.reference,
        name,
        value,
        lcsc,
        assignment,
        not state.exclude_from_bom,
        not state.exclude_from_pos,
        not state.dnp,
        component.footprint_lib_id,
        *placement,
        is_artwork(component, state, assignment),
        unread_number(state, assignment),
        manufacturer_number(state),
        _digest((component.variant_revision(name), placement)),
        overrides.get("Footprint", fields.get("Footprint", component.footprint_lib_id)),
    )


def assembly_snapshot(board: BoardSnapshot, board_id: str) -> BoardVariantSnapshot:
    """Interpret a backend snapshot for the variant matrix.

    ``board_id`` names the plugin's store for the board. A board where
    footprints share a UUID, or where one holds its value or part number
    twice, raises NativeVariantError, naming them.
    """
    _check_unshared(board)
    _check_unrepeated(board)
    components = {component.key: component for component in board.components}
    inventory = tuple(sorted(components))
    states = []
    for key in inventory:
        component = components[key]
        fields = {
            name: record.text for name, record in component.default.fields.items()
        }
        states.extend(
            _state(component, definition.name, fields) for definition in board.variants
        )
    source_token = _digest(
        (
            board.info.board_token,
            [asdict(definition) for definition in board.variants],
            [
                (
                    state.component_id,
                    state.variant_name,
                    state.source_revision,
                    state.side,
                    state.pcb_angle,
                    state.x_mm,
                    state.y_mm,
                    state.pad_count,
                    state.has_tht,
                )
                for state in states
            ],
        )
    )
    return BoardVariantSnapshot(
        board_id,
        board.info.board_token,
        source_token,
        board.variants,
        tuple(states),
        inventory,
        board.current_variant,
    )


def _check_changes(edit: VariantEdit) -> None:
    """Refuse a matrix edit naming an unknown, repeated or ill-typed change."""
    variant = edit.target.variant_name
    changes = dict(edit.changes)
    resets = set(edit.use_base)
    if len(changes) != len(edit.changes) or len(resets) != len(edit.use_base):
        raise NativeVariantError("An edit contains duplicate field keys")
    if (set(changes) | resets) - set(EDITABLE_FIELDS) or set(changes) & resets:
        raise NativeVariantError("Unknown or conflicting editable field keys")
    if resets and (not variant or resets - {"value", "lcsc"}):
        raise NativeVariantError(
            "Use base is supported only for named-variant Value/LCSC fields"
        )
    for key, value in changes.items():
        if key in _EXCLUSIONS:
            if type(value) is not bool:
                raise NativeVariantError(f"{key} requires a boolean inclusion value")
        elif not isinstance(value, str):
            raise NativeVariantError(f"{key} requires text")
        elif "\x00" in value:
            raise NativeVariantError(f"{key} cannot contain a NUL character")
        elif key == "lcsc" and value and not is_lcsc_part(value):
            raise NativeVariantError("LCSC must be empty or a C followed by digits")


def component_edit(component: ComponentRecord, edit: VariantEdit) -> ComponentEdit:
    """Turn a matrix edit into the backend's edit of ``component`` in its variant.

    ``component`` is the footprint as just read, which the caller has
    checked against the target; the edit quotes its revision, so the
    backend refuses it if the footprint or the variant changes before the
    write. A part number is written
    into every field that holds one in the footprint or the variant, or a
    new LCSC field. In Default a new field is hidden; a variant shows none of
    its own. Restoring a variant's inheritance drops its own text for those
    fields. Inclusions are written as the flags that exclude.
    """
    _check_changes(edit)
    variant = edit.target.variant_name
    own = {name: record.text for name, record in component.default.fields.items()}
    state = component.states[variant]
    held = (
        {name: state.fields[name].text for name in state.overridden} if variant else own
    )
    aliases = sorted(assignment_names(own, held))
    use_base: list[str] = []
    for key in edit.use_base:
        use_base.extend(aliases if key == "lcsc" else ["Value"])
    set_fields: dict[str, str] = {}
    flags = []
    for key, value in edit.changes:
        if key in _EXCLUSIONS:
            flags.append((_EXCLUSIONS[key], not value))
        elif key == "lcsc":
            assert isinstance(value, str)
            for name in aliases or ["LCSC"]:
                set_fields[name] = normalize_lcsc(value)
        else:
            assert isinstance(value, str)
            set_fields["Value"] = value
    hidden = (
        ()
        if variant
        else tuple((name, False) for name in set_fields if name not in own)
    )
    return variant_edit(
        component,
        variant,
        set_fields=tuple(set_fields.items()),
        field_visibility=hidden,
        flags=tuple(flags),
        use_base=tuple(dict.fromkeys(use_base)),
    )

"""Read the parts list's facts about each footprint from board records.

Plain functions over ``kicad_backend`` records, with no wx and no KiCad
objects, so the windows and the store share one reading of the board.
"""

from collections.abc import Iterable
import json
import re
from typing import Any, Optional

from .kicad_backend.records import BoardSnapshot, ComponentRecord, ComponentState
from .part_assignments import (
    ResolvedAssignment,
    is_assignment_alias,
    resolve_assignment,
)
from .part_fields import is_mpn_field, mentions_part_number

# The parts list shows footprints whose reference starts with a letter, digit,
# underscore or hyphen.
_LISTED_REFERENCE = re.compile(r"[\w\d-]+")


def is_listed(reference: str) -> bool:
    """Return whether the parts list shows a footprint with this reference."""
    return _LISTED_REFERENCE.match(reference) is not None


def is_placed(component: ComponentRecord) -> bool:
    """Return whether the CPL places a footprint, as far as the board decides that."""
    return (
        is_listed(component.reference)
        and not component.default.dnp
        and not component.default.exclude_from_pos
    )


def find_component(
    snapshot: BoardSnapshot, reference: str
) -> Optional[ComponentRecord]:  # noqa: UP045
    """Return the first footprint with this reference, as KiCad's lookup does."""
    found = snapshot.by_reference(reference)
    return found[0] if found else None


# What a footprint's row decides about assembly, besides its reference.
ASSEMBLY_FACTS = (
    "value",
    "footprint",
    "lcsc",
    "exclude_from_bom",
    "exclude_from_pos",
    "is_dnp",
    "is_artwork",
)


def manufacturer_number(state: ComponentState) -> str:
    """Return a footprint's MPN in one variant, or "" for none.

    Several fields can hold one. Numbers that differ are all given.
    """
    texts = {
        field.text.strip() for name, field in state.fields.items() if is_mpn_field(name)
    }
    return ", ".join(sorted(texts - {""}))


def is_artwork(
    component: ComponentRecord, state: ComponentState, assignment: ResolvedAssignment
) -> bool:
    """Return whether a footprint is a drawing in one variant, as a logo is.

    It has no pads, no LCSC number and no MPN, so there is no part to order or
    place, whatever its flags say. A heatsink has no pads either, but its part
    number says it is one. Two LCSC numbers that conflict count as having one.
    """
    return (
        not component.pads
        and assignment.status not in ("valid", "conflict")
        and not manufacturer_number(state)
    )


def unread_number(state: ComponentState, assignment: ResolvedAssignment) -> str:
    """Return the part number text that is neither one LCSC number nor an MPN.

    Somebody typed it for a part, so a footprint left out as artwork in spite
    of it is worth a warning.
    """
    invalid = assignment.status == "invalid"
    texts = [alias.text for alias in assignment.aliases] if invalid else []
    texts += [
        field.text
        for name, field in state.fields.items()
        if mentions_part_number(name) and not is_assignment_alias(name)
    ]
    return ", ".join(text.strip() for text in texts if text.strip())


def is_in_bom(part: dict[str, Any], include_unassigned: bool) -> bool:
    """Return whether the BOM lists a parts list row's part.

    ``include_unassigned`` keeps a part with no LCSC number.
    """
    return not (
        part["is_artwork"]
        or part["exclude_from_bom"]
        or part.get("is_dnp", False)
        or (not include_unassigned and not part["lcsc"])
    )


def require_single_references(references: Iterable[str]) -> None:
    """Refuse references with a comma in them, which a BOM line can't tell apart.

    A line lists its references with commas between them. One footprint named
    R90,R91 would be read there as R90 and R91, which may be marked "Do not
    populate" or not on the board at all. Every such reference is named.
    """
    joined = dict.fromkeys(name for name in references if "," in name)
    if joined:
        raise ValueError(
            "The BOM lists references with commas between them, so a reference "
            "with a comma in it would be read as several parts: "
            f"{'; '.join(map(repr, joined))}. Give each such footprint a reference "
            "without a comma before generating."
        )


def find_components(
    snapshot: BoardSnapshot, references: Iterable[str]
) -> dict[str, ComponentRecord]:
    """Return the footprint each reference finds, for the references on the board."""
    found = {}
    for reference in references:
        component = find_component(snapshot, reference)
        if component is not None:
            found[reference] = component
    return found


def placement_sides(
    snapshot: BoardSnapshot, references: Iterable[str]
) -> dict[str, frozenset[str]]:
    """Return the sides, "top" or "bottom", of each reference's footprints.

    A panel repeats each reference once per board, and a copy can sit on the
    other side, so one reference can be placed on both. Artwork is not placed.
    References with no part on the board are left out.
    """
    sides = {}
    for reference in references:
        found = frozenset(
            component.side
            for component in snapshot.by_reference(reference)
            if not is_artwork(
                component, component.default, default_assignment(component)[0]
            )
        )
        if found:
            sides[reference] = found
    return sides


def repeated_field_names(snapshot: BoardSnapshot) -> list[tuple[str, str]]:
    """Return (reference, field name) for each name a footprint holds twice.

    KiCad's footprint dialog accepts a second field with a name the
    footprint already has. Footprints come in board order.
    """
    return [
        (component.reference, name)
        for component in snapshot.components
        for name in component.default.duplicate_names
    ]


def first_field_text(state: ComponentState, name: str) -> str:
    """Return the text of the first field with this name, or "" if none.

    KiCad's own Value field comes before any field a user adds with that
    name, and is the one KiCad shows as the footprint's value.
    """
    for record in state.replaced_fields:
        if record.name == name:
            return record.text
    field = state.fields.get(name)
    return field.text if field is not None else ""


def library_item_name(lib_id: str) -> str:
    """Return the footprint name of a "Lib:Name" identifier."""
    return lib_id.split(":", 1)[1] if ":" in lib_id else lib_id


def value_text(component: ComponentRecord) -> str:
    """Return the text of the footprint's Value field, KiCad's own."""
    return first_field_text(component.default, "Value")


def occupied_assignment(
    component: ComponentRecord,
) -> Optional[tuple[str, str]]:  # noqa: UP045
    """Return the first assignment field holding any text, as (name, text).

    Any text occupies the field, including whitespace or a number that is not
    valid, so a preference never fills it. Every field of a name the
    footprint holds twice counts, the earlier first.
    """
    state = component.default
    for name, field in state.fields.items():
        if not is_assignment_alias(name):
            continue
        replaced = (record for record in state.replaced_fields if record.name == name)
        for record in (*replaced, field):
            if record.text != "":
                return name, record.text
    return None


def default_assignment(component: ComponentRecord) -> tuple[ResolvedAssignment, str]:
    """Resolve the footprint's Default assignment fields and its LCSC number."""
    fields = {name: field.text for name, field in component.default.fields.items()}
    return resolve_assignment(fields, {}, "")


def joint_facts(component: ComponentRecord) -> tuple[int, bool]:
    """Return a footprint's solder joints and whether one is through-hole.

    Pads that are bare holes are not solder joints; a counted pad with a
    hole makes the part through-hole.
    """
    joints = [pad for pad in component.pads if pad.kind != "npth"]
    return len(joints), any(pad.has_hole for pad in joints)


def part_facts(component: ComponentRecord) -> dict[str, Any]:
    """Return the parts-list columns one footprint's Default state gives."""
    state = component.default
    assignment, lcsc = default_assignment(component)
    pad_count, has_tht = joint_facts(component)
    flags = {
        "exclude_from_bom": state.exclude_from_bom,
        "exclude_from_pos": state.exclude_from_pos,
        "is_dnp": state.dnp,
    }
    return {
        "key": component.key,
        "reference": component.reference,
        "value": value_text(component),
        "footprint": library_item_name(component.footprint_lib_id),
        "footprint_lib_id": component.footprint_lib_id,
        "lcsc": lcsc,
        "assignment_status": assignment.status,
        **flags,
        "pad_count": pad_count,
        "has_tht": has_tht,
        "is_artwork": is_artwork(component, state, assignment),
        "unread_number": unread_number(state, assignment),
        "mpn": manufacturer_number(state),
        "side": component.side,
        "position_nm": component.position_nm,
        "assembly_flags": json.dumps(flags, sort_keys=True),
    }

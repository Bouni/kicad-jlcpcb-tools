"""Read a board's design variants into records, through KiCad 10's variant API.

A design variant gives a footprint fields and assembly flags of its own. A
footprint keeps a record for each variant that changes it: the record holds
the text of each field the variant overrides and the variant's own DNP and
exclusions. Where a footprint has no record for a variant, the variant
shows the footprint's own fields and flags. Only a dialect that
``holds_variants`` has these calls.
"""

from typing import Any, Optional

from .. import BackendError
from ..records import ComponentState, VariantDefinition, VariantRecord, variant_state


def _kicad_case(name: str) -> str:
    """Fold a variant name the way KiCad compares two, one character at a time.

    KiCad holds "Straße" and "STRASSE", or a name ending in "Σ" and one
    ending in "ς", as two variants; ``casefold`` would make each pair one.
    """
    return "".join(character.lower() for character in name)


def read_definitions(board: Any) -> tuple[VariantDefinition, ...]:
    """Read the board's variants: Default (""), under KiCad's label for it, then each one.

    KiCad lists Default first, under a label it translates, then each
    variant by name with its description. Default is told apart by not being
    one of the board's variants, never by its label. A list KiCad gives
    otherwise, or one naming a variant twice, ignoring case as KiCad does,
    raises BackendError.
    """
    names = [str(name) for name in board.GetVariantNamesForUI()]
    if not names:
        raise BackendError("KiCad returned no Default variant entry")
    if board.HasVariant(names[0]):
        raise BackendError("KiCad's Default variant entry could not be identified")
    definitions = [VariantDefinition("", names[0])]
    seen: set[str] = set()
    for name in names[1:]:
        if not name or _kicad_case(name) in seen or not board.HasVariant(name):
            raise BackendError(f"Invalid or duplicate variant definition: {name}")
        seen.add(_kicad_case(name))
        description = str(board.GetVariantDescription(name))
        definitions.append(VariantDefinition(name, name, description))
    return tuple(definitions)


def read_record(footprint: Any, name: str) -> Optional[VariantRecord]:  # noqa: UP045
    """Read a footprint's record for the variant ``name``; None where it has none."""
    record = footprint.GetVariant(name)
    if record is None:
        return None
    return VariantRecord(
        {str(key): str(text) for key, text in record.GetFields().items()},
        bool(record.GetDNP()),
        bool(record.GetExcludedFromBOM()),
        bool(record.GetExcludedFromPosFiles()),
    )


def write_record(
    pcbnew: Any,
    footprint: Any,
    name: str,
    record: Optional[VariantRecord],  # noqa: UP045
) -> None:
    """Make ``record`` the footprint's record for the variant ``name``; None removes it.

    KiCad replaces a record whole, so a field the record no longer names
    goes, and the variant shows the footprint's own text for it again.
    """
    if record is None:
        if footprint.GetVariant(name) is not None:
            footprint.DeleteVariant(name)
        return
    variant = pcbnew.FOOTPRINT_VARIANT(name)
    variant.SetDNP(record.dnp)
    variant.SetExcludedFromBOM(record.exclude_from_bom)
    variant.SetExcludedFromPosFiles(record.exclude_from_pos)
    for field_name, text in record.fields.items():
        variant.SetFieldValue(field_name, text)
    footprint.SetVariant(variant)


def read_variant_state(
    footprint: Any, name: str, default: ComponentState
) -> ComponentState:
    """Read a footprint's fields and flags in the variant ``name``.

    ``default`` is the footprint's own state; ``variant_state`` puts the
    variant's overrides in place. The flags are the ones KiCad reports for
    the variant. Each field is read again through KiCad's own lookup for the
    variant, and a disagreement raises BackendError. That lookup finds a
    field the footprint holds twice by its first copy, so such a field is
    checked only where the variant overrides it.
    """
    record = read_record(footprint, name)
    overrides = {} if record is None else dict(record.fields)
    state = variant_state(
        default,
        overrides,
        dnp=bool(footprint.GetDNPForVariant(name)),
        exclude_from_bom=bool(footprint.GetExcludedFromBOMForVariant(name)),
        exclude_from_pos=bool(footprint.GetExcludedFromPosFilesForVariant(name)),
        own_record=record is not None,
    )
    repeated = {held.name for held in default.replaced_fields}.difference(overrides)
    for field_name, held in state.fields.items():
        if field_name in repeated:
            continue
        if str(footprint.GetFieldValueForVariant(name, field_name)) != held.text:
            raise BackendError(
                f"KiCad reports two texts for {footprint.GetReference()}'s "
                f'{field_name} field in design variant "{name}"'
            )
    return state

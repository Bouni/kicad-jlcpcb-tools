"""The search the part selector opens with, for one footprint on the board.

There are two ways into the selector -- the main footprint list, and the
variant matrix whenever the board defines design variants -- and both open it
on the same search.  A part number the footprint's own fields give is tried
first: its MPN, then its PART NUMBER.  The value in the catalog's spelling,
then the package the footprint names, is the search when neither finds a part.
Building those searches in one place is what keeps the two from drifting
apart.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .dataview_highlight import simplify_footprint_name
from .part_fields import is_mpn_field, is_part_number_field
from .value_normalize import canonicalize, quantity_for_reference


def prefill_search(reference: str, value: str, footprint: str) -> str:
    """Return the search text the part selector opens with for one footprint.

    ``C1`` valued ``0.1uF`` on ``Capacitor_SMD:C_0603_1608Metric`` gives
    ``100nF 0603``, so a board value of 0.1uF, 4k7 or 100p finds the catalog's
    100nF, 4.7kΩ and 100pF.  The reference designator says which quantity the
    value measures; when it says nothing useful, or the value does not parse,
    the value is passed through untouched.  The footprint adds its package
    designator, or nothing when the name carries none.
    """
    canonical = canonicalize(value, quantity_for_reference(reference))
    text = value if canonical is None else canonical
    package = simplify_footprint_name(footprint)
    return f"{text} {package}" if package else text


@dataclass(frozen=True)
class FieldPrefill:
    """A search taken whole from one of a footprint's own fields."""

    source: str  # the kind of field, as the selector's note names it
    text: str


def field_prefills(fields: Iterable[tuple[str, str]]) -> tuple[FieldPrefill, ...]:
    """Return the searches a footprint's fields offer, in the order to try them.

    ``fields`` are ``(name, text)`` pairs as the footprint holds them.  The
    first filled MPN field comes first, then the first filled PART NUMBER
    field, whatever their order on the footprint.  Each value is used whole,
    with runs of whitespace closed up to the single spaces the search splits
    words on.  A Manufacturer field never prefills: the catalog spells one
    maker several ways.  An LCSC field never does either, since the selector
    is reopened on an assigned part to change it.
    """
    mpn = part_number = ""
    for name, text in fields:
        words = " ".join(text.split())
        if not mpn and is_mpn_field(name):
            mpn = words
        elif not part_number and is_part_number_field(name):
            part_number = words
    prefills = []
    if mpn:
        prefills.append(FieldPrefill("MPN", mpn))
    if part_number:
        prefills.append(FieldPrefill("PART NUMBER", part_number))
    return tuple(prefills)


def shared_prefills(
    parts: Sequence[Sequence[FieldPrefill]],
) -> tuple[FieldPrefill, ...]:
    """Return the field searches every selected part offers with the same text.

    Each source is kept or skipped on its own: parts whose MPNs differ can
    still share a PART NUMBER.
    """
    if not parts:
        return ()
    first, *others = parts
    return tuple(
        prefill for prefill in first if all(prefill in other for other in others)
    )

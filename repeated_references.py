"""Which footprints may share a reference, and what to say of those that may not.

Plain functions over the parts list's rows, with no wx and no KiCad objects,
so a board with design variants and one without follow the same rule.
"""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Optional

# What makes two footprints one part to place, by the name the refusal gives
# each. The full library name counts, not just the short one the CSV files
# show: two libraries can each hold a "Power" footprint.
_COMPARED = {
    "value": ("value",),
    "footprint": ("footprint_lib_id",),
    "solder joints": ("pad_count", "has_tht"),
    "LCSC number": ("lcsc",),
    "MPN": ("mpn",),
    "assembly settings": ("exclude_from_bom", "exclude_from_pos", "is_dnp"),
}

# How much of a refusal fits in a message box.
_SHORT_REFERENCES = 40
_SHORT_LINES = 20
_SHORT_KINDS = 8
_SHORT_PLACES = 4


def _facts(part: dict[str, Any], name: str) -> tuple[Any, ...]:
    """Return a row's facts that the refusal calls ``name``.

    An LCSC number says which part a footprint is, so its MPN counts only
    without one, and is () otherwise.
    """
    if name == "MPN" and part["lcsc"]:
        return ()
    return tuple(part[key] for key in _COMPARED[name])


def is_left_out(part: dict[str, Any]) -> bool:
    """Return whether a part's own flags keep it out of both the BOM and the CPL."""
    return part["is_dnp"] or (part["exclude_from_bom"] and part["exclude_from_pos"])


def _number_text(part: dict[str, Any]) -> str:
    """Return the number that says which part it is, as its line gives it."""
    if part["lcsc"]:
        return part["lcsc"]
    if part["mpn"]:
        return f"no LCSC number, MPN {part['mpn']}"
    return "no LCSC number or MPN"


def _joints_text(part: dict[str, Any]) -> str:
    """Return a part's solder joints, as its line gives them."""
    count = part["pad_count"]
    noun = "joint" if count == 1 else "joints"
    return f"{count} solder {noun}{', through-hole' if part['has_tht'] else ''}"


def _outputs_text(part: dict[str, Any]) -> str:
    """Return which files a part's flags put it in, as its line gives them."""
    if part["is_dnp"]:
        return "DNP"
    if is_left_out(part):
        return "excluded from both"
    if part["exclude_from_bom"]:
        return "in the CPL only"
    if part["exclude_from_pos"]:
        return "in the BOM only"
    return "in the BOM and CPL"


def place_text(part: dict[str, Any]) -> str:
    """Return where a footprint is: its side, and its position on the sheet."""
    x, y = (length / 1_000_000 for length in part["position_nm"])
    return f"{part['side']} ({x:.2f}, {y:.2f})"


@dataclass(frozen=True)
class ReferenceConflict:
    """A reference whose footprints don't match."""

    reference: str
    differences: tuple[str, ...]  # what differs between them
    # what each kind of footprint is, and where every footprint of it is
    kinds: tuple[tuple[str, tuple[str, ...]], ...]

    def lines(
        self,
        most_kinds: Optional[int] = None,  # noqa: UP045
        most_places: Optional[int] = None,  # noqa: UP045
    ) -> list[str]:
        """List the footprints, those of one kind on one line.

        ``most_kinds`` and ``most_places`` cut the list short, and it says so.
        """
        count = sum(len(places) for _kind, places in self.kinds)
        lines = [
            f"{self.reference} is on {count} footprints, which differ in "
            f"{and_list(self.differences)}:"
        ]
        for kind, places in self.kinds[:most_kinds]:
            shown = ", ".join(places[:most_places])
            more = len(places) - len(places[:most_places])
            lines.append(f"  - {kind}: {shown}{f' and {more} more' if more else ''}")
        if more := len(self.kinds) - len(self.kinds[:most_kinds]):
            lines.append(f"  … and {more} more. The log lists every footprint.")
        return lines


def and_list(names: Sequence[str]) -> str:
    """Join names as a sentence lists them."""
    return " and ".join(filter(None, (", ".join(names[:-1]), names[-1])))


class ReferencesDiffer(ValueError):
    """Footprints share a reference but are not one part, which the user can fix.

    Its text lists every such footprint.
    """

    def __init__(self, conflicts: Sequence[ReferenceConflict]) -> None:
        self.conflicts = tuple(conflicts)
        super().__init__(
            self._text([line for each in self.conflicts for line in each.lines()])
        )

    def _text(
        self,
        listed: Sequence[str],
        most_references: Optional[int] = None,  # noqa: UP045
    ) -> str:
        """Put the listed footprints between the references and the way out."""
        named = [each.reference for each in self.conflicts[:most_references]]
        more = len(self.conflicts) - len(named)
        references = f"{', '.join(named)}{f' and {more} more' if more else ''}"
        return "\n".join(
            (
                f"Footprints share these references but don't match: {references}.",
                "",
                *listed,
                "",
                "Positions are in mm from the page origin. Give each footprint its "
                "own reference, or make the copies match. Footprints that aren't "
                "assembled can share a reference if all of them are DNP or excluded "
                "from both the BOM and the position files.",
            )
        )

    def short_text(self) -> str:
        """Return the text cut to what fits in a message box.

        The view logs the whole text, which this one sends the user to for
        the rest.
        """
        listed: list[str] = []
        for shown, conflict in enumerate(self.conflicts):
            lines = conflict.lines(_SHORT_KINDS, _SHORT_PLACES)
            if len(listed) + len(lines) > _SHORT_LINES:
                more = len(self.conflicts) - shown
                noun = "reference" if more == 1 else "references"
                listed.append(
                    f"… and {more} more {noun}. The log lists every footprint."
                )
                break
            listed += lines
        return self._text(listed, _SHORT_REFERENCES)


def _conflict(reference: str, copies: Sequence[dict[str, Any]]) -> ReferenceConflict:
    """Describe the footprints that share a reference and don't match."""
    differences = tuple(
        name
        for name in _COMPARED
        if len({_facts(part, name) for part in copies} - {()}) > 1
    )
    columns: tuple[Callable[[dict[str, Any]], str], ...] = (
        lambda part: part["value"] or "no value",
        lambda part: part["footprint_lib_id"],
        *((_joints_text,) if "solder joints" in differences else ()),
        _number_text,
        _outputs_text,
    )
    kinds: dict[str, list[str]] = {}
    for part in copies:
        kind = ", ".join(column(part) for column in columns)
        kinds.setdefault(kind, []).append(place_text(part))
    return ReferenceConflict(
        reference,
        differences,
        tuple((kind, tuple(places)) for kind, places in kinds.items()),
    )


def require_matching_copies(parts: Iterable[dict[str, Any]]) -> None:
    """Refuse footprints that share a reference but not what is assembled there.

    A panel repeats every reference once per board. Its copies agree, so the
    BOM names the reference once, as JLC requires, and each copy is placed.
    Copies that differ, even only in the library their footprint comes from,
    its solder joints or whether one is through-hole, could take another
    footprint's part, so they stop generation with ReferencesDiffer, which
    lists every one of them.

    Artwork is no part at all, so a logo or a QR code conflicts with nothing.
    Copies whose own flags keep them out of both outputs (DNP, or excluded
    from the BOM and the position file) take no part either, so they match
    one another whatever else they carry.
    """
    copies: dict[str, list[dict[str, Any]]] = {}
    for part in parts:
        if not part["is_artwork"]:
            copies.setdefault(part["reference"], []).append(part)
    conflicts = [
        _conflict(reference, sharing)
        for reference, sharing in copies.items()
        if len(
            {
                None
                if is_left_out(part)
                else tuple(_facts(part, name) for name in _COMPARED)
                for part in sharing
            }
        )
        > 1
    ]
    if conflicts:
        raise ReferencesDiffer(conflicts)

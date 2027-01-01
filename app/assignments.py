"""Assigning, clearing and excluding parts on the board.

Each operation reads the board when it starts, writes one batch, and
returns an ``Outcome``: the rows it changed with the facts to show for
them, and the lines for the user's log. A failed outcome changed nothing on
the board; a notice has said why. A footprint that shares its UUID or its
reference with another is left out of each, and its line names it.
"""

from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
import sqlite3
from typing import TYPE_CHECKING, Any, Optional

from ..board_parts import find_component, find_components, library_item_name, value_text
from ..derive_params import params_for_part
from ..kicad_backend import BoardSnapshot, ComponentEdit, ComponentRecord, default_edit
from ..lcsc import Lcsc, is_lcsc_part, normalize_lcsc
from ..part_assignments import is_assignment_alias
from .notify import Message

if TYPE_CHECKING:
    from .session import PluginSession


@dataclass(frozen=True)
class PartUpdate:
    """One parts-list row an operation changed, with its facts afterwards.

    ``key`` is that of the footprint the operation edited, which tells its row
    from those of others with the same reference. An assignment gives the number
    and the catalog's type, stock and parameters. An exclusion change gives the
    two flags as the board now holds them.
    """

    reference: str
    key: str
    lcsc: str = ""
    part_type: str = ""
    stock: Any = ""
    params: str = ""
    exclude_from_bom: Optional[bool] = None  # noqa: UP045
    exclude_from_pos: Optional[bool] = None  # noqa: UP045


@dataclass(frozen=True)
class Outcome:
    """What an operation did, for the view to show.

    ``ok`` is false when the operation changed nothing. ``details`` holds
    catalog facts the part selector supplied, for the view's catalog cache.
    """

    ok: bool = True
    updates: tuple[PartUpdate, ...] = ()
    messages: tuple[Message, ...] = ()
    details: Optional[Mapping[str, Any]] = None  # noqa: UP045

    @property
    def references(self) -> list[str]:
        """Return the references of the changed rows, in order."""
        return [update.reference for update in self.updates]


@dataclass(frozen=True)
class TypedPart:
    """What the catalog says about a typed LCSC number.

    ``unlisted`` means the catalog does not list it, so the user is asked
    before it is assigned with empty ``details``.
    """

    details: dict[str, Any]
    unlisted: bool = False


def repeated_assignment_fields(component: ComponentRecord) -> tuple[str, ...]:
    """Return the assignment fields the footprint holds more than once."""
    return tuple(
        name for name in component.default.duplicate_names if is_assignment_alias(name)
    )


def _repeated_note(reference: str, repeated: Sequence[str], holds: str) -> Message:
    """Say what every field of a repeated name now holds.

    ``repeated`` names the assignment fields the footprint holds more than
    once, in its order. It is true whether the operation wrote them or they
    already held it.
    """
    named = " and more than one named ".join(f'"{name}"' for name in repeated)
    return Message.warning(
        f"Footprint {reference} has more than one field named {named}; {holds}."
    )


def _editable(
    board: BoardSnapshot,
    targets: Iterable[tuple[str, ComponentRecord]],
) -> tuple[list[tuple[str, ComponentRecord]], list[Message]]:
    """Set aside the footprints an action can't be sure of, with a line naming each.

    KiCad tells footprints apart by UUID. Two that share one are keyed by
    their places on the board, so the backend writes no edit to either. An
    action names footprints by reference, so one whose reference another
    footprint shares can't be told from it either. An action edits the
    rest. Return the rest, in order, and one line for each reference set
    aside.
    """
    kept = []
    skipped: dict[str, Message] = {}
    for reference, component in targets:
        if component.uuid_count > 1:
            shared = "UUID"
        elif len(board.by_reference(reference)) > 1:
            shared = "reference"
        else:
            kept.append((reference, component))
            continue
        skipped.setdefault(reference, cannot_tell_apart(reference, shared))
    return kept, list(skipped.values())


def cannot_tell_apart(reference: str, shared: str) -> Message:
    """Return the line naming a footprint whose UUID or reference another shares."""
    return Message.warning(
        f"Skipped {reference}: it shares its {shared} with another footprint, "
        "so it can't be told apart from it for certain."
    )


def assignment_edit(component: ComponentRecord, lcsc: str) -> ComponentEdit:
    """Write ``lcsc``, or "" to clear, into the footprint's assignment fields.

    Every field that holds an assignment gets the number, so a stale alias
    never comes back once another is edited; so does every field of a name
    the footprint repeats. A footprint with none gets a hidden LCSC field.
    """
    lcsc = normalize_lcsc(lcsc)
    if lcsc and not is_lcsc_part(lcsc):
        raise ValueError("LCSC must be empty or a C followed by digits")
    state = component.default
    names = [name for name in state.fields if is_assignment_alias(name)]
    return default_edit(
        component,
        set_fields=tuple((name, lcsc) for name in names or ["LCSC"]),
        field_visibility=() if names else (("LCSC", False),),
    )


class Assignments:
    """The assignment operations of one session."""

    def __init__(self, session: "PluginSession") -> None:
        self.session = session

    def _remembers(self) -> bool:
        """Return whether assignments keep the part preferences up to date."""
        return bool(
            self.session.settings.get("part_preferences", {}).get(
                "remember_lcsc_assignments", True
            )
        )

    def _find(
        self, references: Sequence[str], action: str
    ) -> Optional[tuple[list[tuple[str, ComponentRecord]], list[Message]]]:  # noqa: UP045
        """Read the board for ``action`` and find the footprint each reference names.

        Return those an edit can reach, in order, and a line for each
        footprint set aside because it shares its UUID. None means there is
        no store, or the board could not be read; a notice says why.
        """
        session = self.session
        if session.store is None:
            return None
        if (board := session.read_for(action)) is None:
            return None
        return _editable(
            board,
            (
                (reference, footprint)
                for reference in dict.fromkeys(references)
                if (footprint := find_component(board, reference)) is not None
            ),
        )

    def assign(
        self,
        assignments: Mapping[str, str],
        *,
        details: Optional[Mapping[str, Mapping[str, Any]]] = None,  # noqa: UP045
        remember: bool = False,
        require_catalog: bool = True,
    ) -> Outcome:
        """Assign LCSC numbers by reference, as one batch.

        Numbers arrive as text from the part selector, the clipboard, the
        Enter LCSC prompt and saved preferences, so they are parsed once,
        here; one that names no part is skipped, as is a reference the board
        no longer has. ``details`` gives catalog facts by number; the rest are
        read from the catalog. With ``remember`` and the setting on, each part
        is remembered for its footprint and value.
        """
        session = self.session
        if session.store is None or (
            require_catalog and not session.catalog.available()
        ):
            return Outcome(False)
        if (board := session.read_for("apply LCSC assignments")) is None:
            return Outcome(False)
        messages = []
        parts = {}
        for reference, number in assignments.items():
            if (part := Lcsc.parse(number)) is None:
                messages.append(
                    Message.warning(
                        f"Skipped {reference}: {number!r} does not name an LCSC part."
                    )
                )
            else:
                parts[reference] = part
        kept, skipped = _editable(board, find_components(board, parts).items())
        messages.extend(skipped)
        footprints = dict(kept)
        if not footprints:
            return Outcome(False, messages=tuple(messages))
        # The caller's details are keyed by whatever text it holds, so they
        # are parsed too rather than compared against a canonical key.
        supplied = {
            part: row
            for number, row in (details or {}).items()
            if (part := Lcsc.parse(number)) is not None
        }
        catalog = {}
        try:
            for part in dict.fromkeys(parts[reference] for reference in footprints):
                row = supplied.get(part)
                if row is None:
                    row = session.catalog.part_details(part)
                catalog[part] = (row, params_for_part(row))
        except (sqlite3.Error, OSError) as error:
            session.report(error, f"Unable to apply LCSC assignments: {error}")
            return Outcome(False, messages=tuple(messages))
        edits = [
            assignment_edit(footprint, str(parts[reference]))
            for reference, footprint in footprints.items()
        ]
        if not session.apply("apply LCSC assignments", edits):
            return Outcome(False, messages=tuple(messages))
        updates = []
        preferences = []
        for reference, footprint in footprints.items():
            lcsc = str(parts[reference])
            row, params = catalog[parts[reference]]
            stock = row.get("stock")
            update = PartUpdate(
                reference,
                footprint.key,
                lcsc,
                row.get("type", ""),
                stock if stock is not None else "",
                params,
            )
            updates.append(update)
            if repeated := repeated_assignment_fields(footprint):
                messages.append(
                    _repeated_note(reference, repeated, f"each now holds {lcsc}")
                )
            preferences.append(
                (
                    library_item_name(footprint.footprint_lib_id),
                    value_text(footprint),
                    lcsc,
                )
            )
        remembered = Outcome()
        if remember and self._remembers():
            remembered = session.preferences.remember(preferences, automatic=True)
        return Outcome(True, tuple(updates), (*messages, *remembered.messages))

    def assign_selected(
        self, references: Sequence[str], lcsc: str, part_type: str, stock: object
    ) -> Outcome:
        """Assign the part chosen in the part selector, and remember it.

        The selector's type and stock replace the catalog's. A part the
        catalog lists comes back in ``details``, so the view can cache what
        the selector showed.
        """
        session = self.session
        part = Lcsc.parse(lcsc)
        try:
            details = session.catalog.part_details(part) if part is not None else {}
        except (sqlite3.Error, OSError) as error:
            session.report(error, f"Unable to read the selected part: {error}")
            return Outcome(False)
        # An unlisted number must stay a cached miss, or it reads as listed.
        listed = bool(details)
        details.update(type=part_type, stock=stock)
        outcome = self.assign(
            dict.fromkeys(references, lcsc), details={lcsc: details}, remember=True
        )
        if outcome.ok and listed and part is not None:
            outcome = replace(outcome, details=deepcopy(details))
        return outcome

    def check_typed_part(self, lcsc: str) -> Optional[TypedPart]:  # noqa: UP045
        """Look a typed number up in the catalog before it is assigned.

        The catalog lists only JLC's assembly library, yet JLC also assembles
        LCSC-only parts it buys in through pre-order or global sourcing, and a
        catalog can be older than the part, so a number it does not list is
        asked about. With no catalog, or while Update library rewrites it,
        there is nothing to check. None means the lookup failed; a notice says
        why.
        """
        catalog = self.session.catalog
        if not catalog.available() or catalog.updating():
            return TypedPart({})
        part = Lcsc.parse(lcsc)
        try:
            details = catalog.part_details(part) if part is not None else {}
        except (sqlite3.Error, OSError) as error:
            self.session.report(
                error, f"Unable to look up {lcsc} in the parts catalog: {error}"
            )
            return None
        return TypedPart(details) if details else TypedPart({}, unlisted=True)

    def clear(self, references: Sequence[str]) -> Outcome:
        """Clear the LCSC numbers of the footprints these references find.

        With the remembering setting on, a part preference that names a
        cleared number is forgotten, so opening the plugin again does not
        fill the number back in.
        """
        session = self.session
        if (found := self._find(references, "clear LCSC assignments")) is None:
            return Outcome(False)
        targets, skipped = found
        if not targets or not session.apply(
            "clear LCSC assignments",
            [assignment_edit(footprint, "") for _reference, footprint in targets],
        ):
            return Outcome(False, messages=tuple(skipped))
        updates = tuple(
            PartUpdate(reference, footprint.key) for reference, footprint in targets
        )
        forgotten = Outcome()
        if self._remembers():
            # Assignment fields that disagree each held a number, as did
            # each field of a repeated name.
            forgotten = session.preferences.forget(
                (
                    library_item_name(footprint.footprint_lib_id),
                    value_text(footprint),
                    normalize_lcsc(field.text),
                )
                for _reference, footprint in targets
                for field in (
                    *footprint.default.replaced_fields,
                    *footprint.default.fields.values(),
                )
                if is_assignment_alias(field.name)
            )
        return Outcome(
            True,
            updates,
            (
                *skipped,
                *(
                    _repeated_note(reference, repeated, "each is now empty")
                    for reference, footprint in targets
                    if (repeated := repeated_assignment_fields(footprint))
                ),
                *forgotten.messages,
            ),
        )

    def set_exclusions(
        self,
        references: Sequence[str],
        *,
        exclude_from_bom: Optional[bool] = None,  # noqa: UP045
        exclude_from_pos: Optional[bool] = None,  # noqa: UP045
    ) -> Outcome:
        """Give these references one BOM exclusion, position exclusion, or both.

        A flag left as None keeps each footprint's own.
        """
        if (found := self._find(references, "change assembly exclusions")) is None:
            return Outcome(False)
        flags = {
            name: value
            for name, value in (
                ("exclude_from_bom", exclude_from_bom),
                ("exclude_from_pos", exclude_from_pos),
            )
            if value is not None
        }
        return self._write_exclusions(*found, flags)

    def toggle(self, references: Sequence[str], *, bom: bool, pos: bool) -> Outcome:
        """Include these references in the BOM, the position file, or both, or exclude them.

        They all end up alike: when any is excluded from any of the chosen
        outputs, all are included in them, and otherwise all are excluded.
        """
        if (found := self._find(references, "change assembly exclusions")) is None:
            return Outcome(False)
        targets, skipped = found
        names = [
            name
            for name, chosen in (("exclude_from_bom", bom), ("exclude_from_pos", pos))
            if chosen
        ]
        any_excluded = any(
            getattr(footprint.default, name)
            for _reference, footprint in targets
            for name in names
        )
        return self._write_exclusions(
            targets, skipped, dict.fromkeys(names, not any_excluded)
        )

    def _write_exclusions(
        self,
        targets: Sequence[tuple[str, ComponentRecord]],
        skipped: Sequence[Message],
        flags: Mapping[str, bool],
    ) -> Outcome:
        """Write the same flags to every target, as one batch."""
        edits = [
            default_edit(footprint, flags=tuple(flags.items()))
            for _reference, footprint in targets
        ]
        if not edits or not self.session.apply("change assembly exclusions", edits):
            return Outcome(False, messages=tuple(skipped))
        updates = tuple(
            PartUpdate(
                reference,
                footprint.key,
                exclude_from_bom=flags.get(
                    "exclude_from_bom", footprint.default.exclude_from_bom
                ),
                exclude_from_pos=flags.get(
                    "exclude_from_pos", footprint.default.exclude_from_pos
                ),
            )
            for reference, footprint in targets
        )
        return Outcome(True, updates, tuple(skipped))

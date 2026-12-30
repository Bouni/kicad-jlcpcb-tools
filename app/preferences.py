"""Part preferences: the part remembered for each footprint and value.

Saving remembers the selected rows' parts; applying fills the selected rows
from what is remembered; opening the plugin fills empty assignments once.
"""

from collections.abc import Collection, Iterable, Sequence
from dataclasses import replace
import sqlite3
from typing import TYPE_CHECKING, Any, Optional

from ..board_parts import find_component, is_listed, occupied_assignment, part_facts
from ..kicad_backend import BoardSnapshot
from ..natural_sort import natural_sort_key
from .assignments import Outcome, cannot_tell_apart
from .notify import Message

if TYPE_CHECKING:
    from .session import PluginSession


def _listed_part(board: BoardSnapshot, reference: str) -> Optional[dict[str, Any]]:  # noqa: UP045
    """Return the parts-list facts of a listed reference, as this read holds them.

    They come from the board the operation read, not the window's store,
    which reads the board through the window.
    """
    component = find_component(board, reference) if is_listed(reference) else None
    return part_facts(component) if component is not None else None


def _listed_parts(board: BoardSnapshot) -> list[dict[str, Any]]:
    """Return the parts-list facts of every listed footprint, ordered by reference."""
    return sorted(
        (
            part_facts(component)
            for component in board.components
            if is_listed(component.reference)
        ),
        key=lambda part: natural_sort_key(part["reference"]),
    )


class Preferences:
    """The part preference operations of one session."""

    def __init__(self, session: "PluginSession") -> None:
        self.session = session

    def remember(
        self, preferences: Iterable[tuple[str, str, str]], *, automatic: bool = False
    ) -> Outcome:
        """Remember one action's parts by footprint and value, all or none.

        A preference needs both a footprint and a value, and is kept only
        for a number that names a part. ``automatic`` says an assignment
        remembered it, which the user can turn off in Settings. The outcome
        holds the line for the log.
        """
        complete = [
            preference
            for preference in preferences
            if all(isinstance(text, str) and text.strip() for text in preference[:2])
        ]
        if not complete:
            return Outcome()
        try:
            saved = self.session.catalog.save_part_preferences(complete)
        except sqlite3.Error as error:
            self.session.report(error, f"Unable to save part preferences: {error}")
            return Outcome(False)
        if not saved:
            return Outcome()
        text = f"Saved {saved} part preference(s)."
        if automatic:
            text += (
                " To disable automatic remembering, clear 'Remember my part preferences'"
                " in Settings > Part preferences."
            )
        return Outcome(messages=(Message.info(text),))

    def forget(self, preferences: Iterable[tuple[str, str, str]]) -> Outcome:
        """Forget these parts where the preference for footprint and value names them.

        A preference that names another part stays. The outcome holds the
        line for the log.
        """
        complete = [preference for preference in preferences if all(preference)]
        if not complete:
            return Outcome()
        try:
            forgotten = self.session.catalog.forget_part_preferences(complete)
        except sqlite3.Error as error:
            self.session.report(error, f"Unable to forget part preferences: {error}")
            return Outcome(False)
        if not forgotten:
            return Outcome()
        return Outcome(
            messages=(Message.info(f"Forgot {forgotten} part preference(s)."),)
        )

    def save(self, references: Sequence[str]) -> Outcome:
        """Remember the parts these references are assigned, as the board holds them.

        A reference that more than one footprint holds is left out and named,
        as ``apply`` leaves it: a lookup by reference would read the first
        footprint's part, whichever row was selected.
        """
        session = self.session
        if session.store is None:
            return Outcome(False)
        if (board := session.read_for("save part preferences")) is None:
            return Outcome(False)
        parts = []
        skipped = []
        for reference in dict.fromkeys(references):
            if len(board.by_reference(reference)) > 1:
                skipped.append(cannot_tell_apart(reference, "reference"))
            else:
                parts.append(_listed_part(board, reference))
        preferences = [
            (part["footprint"], part["value"], part["lcsc"]) for part in parts if part
        ]
        outcome = self.remember(preferences)
        return replace(outcome, messages=(*skipped, *outcome.messages))

    def apply(self, references: Sequence[str]) -> Outcome:
        """Assign these references the parts remembered for their footprint and value.

        A reference that more than one footprint holds is left out and named,
        as every assignment leaves it: a lookup by reference would read the
        first footprint's footprint and value.
        """
        session = self.session
        if session.store is None:
            return Outcome(False)
        if (board := session.read_for("apply part preferences")) is None:
            return Outcome(False)
        assignments = {}
        skipped = []
        try:
            for reference in dict.fromkeys(references):
                if len(board.by_reference(reference)) > 1:
                    skipped.append(cannot_tell_apart(reference, "reference"))
                    continue
                part = _listed_part(board, reference)
                if part is None:
                    continue
                footprint, value = part["footprint"], part["value"]
                if footprint and value:
                    preference = session.catalog.part_preference(footprint, value)
                    if preference:
                        assignments[reference] = preference
        except sqlite3.Error as error:
            session.report(error, f"Unable to apply part preferences: {error}")
            return Outcome(False)
        if not assignments:
            return Outcome(False, messages=tuple(skipped))
        outcome = session.assignments.assign(assignments)
        messages = (*skipped, *outcome.messages)
        if outcome.updates:
            messages += (
                Message.info(
                    f"Applied part preferences to {len(outcome.updates)} assignment(s)."
                ),
            )
        return replace(outcome, messages=messages)

    def fill_empty(self, *, skip: Collection[str] = ()) -> Outcome:
        """Fill every truly empty assignment from part preferences, once on opening.

        A part is filled only when it has a footprint and a value, is placed
        and in the BOM, and no assignment field holds any text. One whose
        UUID or reference another footprint shares is left out and named, as
        every assignment leaves it. ``skip`` names footprints, by UUID, that
        legacy recovery still holds back.
        """
        session = self.session
        if session.store is None:
            return Outcome(False)
        if (
            board := session.read_for("fill assignments from part preferences")
        ) is None:
            return Outcome(False)
        messages = []
        remembered = {}
        assignments = {}
        try:
            for part in _listed_parts(board):
                # Each row holds its own footprint's facts, whatever its reference.
                if (
                    part["lcsc"]
                    or not part["footprint"]
                    or not part["value"]
                    or part["exclude_from_bom"]
                    or part["exclude_from_pos"]
                    or part["is_dnp"]
                ):
                    continue
                reference = part["reference"]
                # assign() leaves out and names a reference that more than one
                # footprint holds, whichever of them this row is, so the first
                # footprint's UUID and fields say nothing about it.
                repeated = len(board.by_reference(reference)) > 1
                footprint = find_component(board, reference)
                if footprint is None or (not repeated and footprint.uuid in skip):
                    continue
                key = (part["footprint"], part["value"])
                if key not in remembered:
                    remembered[key] = session.catalog.part_preference(*key)
                if lcsc := remembered[key]:
                    if not repeated and (occupied := occupied_assignment(footprint)):
                        name, text = occupied
                        messages.append(
                            Message.info(
                                f"Skipped part preference for {reference}: "
                                f"field {name!r} already contains {text!r}."
                            )
                        )
                    else:
                        assignments[reference] = lcsc
            if not assignments:
                return Outcome(False, messages=tuple(messages))
            outcome = session.assignments.assign(assignments)
        except sqlite3.Error as error:
            session.report(
                error, f"Unable to fill assignments from part preferences: {error}"
            )
            return Outcome(False, messages=tuple(messages))
        messages.extend(outcome.messages)
        if outcome.updates:
            messages.append(
                Message.info(
                    f"Filled {len(outcome.updates)} empty LCSC assignment(s) from part "
                    "preferences. To disable, clear 'Parts preferences fill in empty "
                    "LCSC assignments' in Settings > Part preferences."
                )
            )
        return replace(outcome, messages=tuple(messages))

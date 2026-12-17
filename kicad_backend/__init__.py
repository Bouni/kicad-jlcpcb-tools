"""Reach the open KiCad board through one interface, whichever way KiCad offers.

Shared code reads the board through ``BoardBackend`` and sees only the
immutable records in ``records``; ``fake`` holds a board in memory for
tests. The ``swig`` package implements the interface over KiCad's SWIG
bindings, and writes edits inside KiCad's undo step. Other code still works
on SWIG objects, among them fabrication, DRC, the variant adapter and the
editor's selection, until later changes move it behind the interface.
"""

from collections.abc import Sequence
from typing import Protocol

from .records import (
    BoardInfo,
    BoardSnapshot,
    ComponentEdit,
    ComponentRecord,
    ComponentState,
    CourtyardShape,
    FieldRecord,
    PadRecord,
    VariantDefinition,
    component_state,
    default_edit,
    footprint_keys,
)


class BackendError(RuntimeError):
    """A board operation could not be completed."""


class BoardChanged(BackendError):
    """The board was closed, or another board is open in its place."""


class BoardUnread(BoardChanged):
    """A batch was written and kept, but the board could not be read again.

    What the caller read before the write no longer shows the board, and an
    edit worked out from it could undo the write, so the board is refused as
    if it had changed. The backend refuses every later edit, as it does once
    a failed write could not be undone, so an editor holding a read of its
    own, such as the variant matrix, cannot write from it either.
    """


class StaleTarget(BackendError):
    """A footprint changed since the state an edit quotes; nothing was written."""


class EditRejected(BackendError):
    """An edit batch was not applied, and the board holds what it held before.

    Either the batch asks for something no backend may write, such as an
    edit to a footprint that shares its UUID with another, or KiCad refused
    or did not keep a write and every footprint the batch had touched was
    restored.
    """


class EditRecoveryFailed(BackendError):
    """A failed write could not be undone; the backend refuses further edits.

    The board may hold part of the batch. Only reopening the board, after
    inspecting it, clears this.
    """


class Unsupported(BackendError):
    """The running KiCad cannot do what was asked: its major has no dialect."""


# What a backend says when a failed write could not be undone, and again for
# every edit it is asked for after that.
EDIT_RECOVERY_FAILED = (
    "Board edit recovery failed; reopen the plugin and inspect the board before editing"
)
# What the plugin says once the board it was opened for is gone or replaced,
# and once a board edit could not be put back. Both stop part assignments.
BOARD_REPLACED_REASON = "The PCB was closed, replaced, or saved under another name."
BOARD_REPLACED = f"{BOARD_REPLACED_REASON} Reopen JLCPCB Tools."
BOARD_UNRESTORED = (
    "A board edit could not be restored. Inspect the PCB and reopen JLCPCB Tools."
)
BOARD_UNREAD = (
    "A board edit was applied to the open PCB, but the PCB could not be read "
    "again. Inspect the PCB and reopen JLCPCB Tools."
)


class BoardBackend(Protocol):
    """The board operations shared code may use."""

    def info(self) -> BoardInfo:
        """Identify the open board without reading its footprints.

        Raise BoardChanged when no board is open.
        """
        ...

    def snapshot(self) -> BoardSnapshot:
        """Read every footprint of the open board.

        Raise BoardChanged when no board is open.
        """
        ...

    def edits_needed(self, edits: Sequence[ComponentEdit]) -> bool:
        """Check a batch without writing; return whether it changes the board.

        Raise EditRejected for a batch no backend may write and StaleTarget
        when a footprint changed since the state its edit quotes. KiCad marks
        the board modified for every action it wraps, even one that changes
        nothing, so callers skip ``apply`` when this returns False.
        """
        ...

    def apply(self, label: str, edits: Sequence[ComponentEdit]) -> BoardSnapshot:
        """Write a batch as one undo step, check it, and read the board again.

        ``label`` says what the batch does, in the words the user chose the
        action by. The whole batch is checked before anything is written; a
        write that fails is undone. Raise EditRejected or StaleTarget with
        nothing written, EditRecoveryFailed when a failed write could not be
        undone, and BoardUnread when the write was kept but the board could
        not be read again, which includes finding another board, or none, in
        its place: the batch landed all the same.
        """
        ...


__all__ = [
    "BOARD_REPLACED",
    "BOARD_REPLACED_REASON",
    "BOARD_UNREAD",
    "BOARD_UNRESTORED",
    "EDIT_RECOVERY_FAILED",
    "BackendError",
    "BoardBackend",
    "BoardChanged",
    "BoardInfo",
    "BoardSnapshot",
    "BoardUnread",
    "ComponentEdit",
    "ComponentRecord",
    "ComponentState",
    "CourtyardShape",
    "EditRecoveryFailed",
    "EditRejected",
    "FieldRecord",
    "PadRecord",
    "StaleTarget",
    "Unsupported",
    "VariantDefinition",
    "component_state",
    "default_edit",
    "footprint_keys",
]

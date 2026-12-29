"""The variant matrix's session: its view of the board, its edits, its output variant.

``PluginSession.open_variants`` opens it for the window that shows the
matrix. It reads and writes the board through the plugin's session, so the board lock
refuses a board for both, and interprets the board as ``variant.assembly``
does. Its edits are written as one batch, as one undo step.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional, Protocol

from ..kicad_backend.edits import stale_target
from ..variant.assembly import (
    BoardVariantSnapshot,
    StaleVariantTarget,
    VariantTarget,
    assembly_snapshot,
    component_edit,
)

if TYPE_CHECKING:
    from ..kicad_backend import BoardSnapshot, ComponentEdit, ComponentRecord
    from ..variant.assembly import VariantEdit
    from .session import PluginSession

# What a matrix write does when its caller names nothing else: a cell edit.
EDIT_LABEL = "edit design variants"


class VariantCache(Protocol):
    """The project's variant store, as the session uses it.

    ``board_id`` names the board's lifetime in the store; an edit made in
    another refuses to apply.
    """

    board_id: str

    def ensure_current_board(self) -> None:
        """Raise BoardChanged unless the editor still has the store's board."""
        ...

    def get_output_variant(self) -> Optional[str]:  # noqa: UP045
        """Return the variant last chosen for output, if one was."""
        ...

    def set_output_variant(self, variant_name: str) -> None:
        """Remember the variant chosen for output."""
        ...


def _component(board: BoardSnapshot, target: VariantTarget) -> ComponentRecord:
    """Return the footprint a target names, refusing one that is gone or lacks its variant."""
    try:
        component = board.get(target.component_id)
    except KeyError:
        raise StaleVariantTarget("The target component no longer exists") from None
    if target.variant_name not in component.states:
        raise StaleVariantTarget(f"Variant is unavailable: {target.variant_name}")
    return component


class VariantSessionError(RuntimeError):
    """An operation no longer has a valid, unambiguous native target."""


class ReadAfterWriteFailed(VariantSessionError):
    """A write is on the board, but the board could not be read back to show it."""


@dataclass(frozen=True)
class AssignmentSession:
    """Immutable destinations captured when the assignment window is activated."""

    serial: int
    targets: tuple[VariantTarget, ...]


class VariantSession:
    """Own one board lifetime, coherent projection and independent output target.

    The board is read and written through the window's ``PluginSession``,
    which checks it first: whether the board may be trusted at all is the
    board lock's, shared with the window. ``reliable`` says only whether the
    matrix's last read and projection are coherent, which ``refresh``
    restores.
    """

    def __init__(self, session: PluginSession, cache: VariantCache) -> None:
        self.board_session = session
        self.lock = session.lock
        self.cache = cache
        self.snapshot: BoardVariantSnapshot
        self.reliable = False
        self.generating = False
        self._generation_snapshot: Optional[BoardVariantSnapshot] = None
        self._assignment: Optional[AssignmentSession] = None
        self._serial = 0
        self.refresh()
        remembered = cache.get_output_variant()
        self.output_variant = (
            self.snapshot.native_variant_name if remembered is None else remembered
        )

    def _check_board(self) -> None:
        """Refuse a board the window's session refuses.

        Another board, or none, trips the lock, so the window refuses it too.
        """
        try:
            self.board_session.check_board()
        except Exception:
            self.reliable = False
            self._assignment = None
            raise
        self.cache.ensure_current_board()

    def read(self) -> BoardVariantSnapshot:
        """Read the board again, as the matrix interprets it, without publishing it."""
        return assembly_snapshot(self.board_session.read_board(), self.cache.board_id)

    def variant_fields(
        self, targets: Sequence[VariantTarget]
    ) -> tuple[tuple[tuple[str, str], ...], ...]:
        """Read each target's ``(name, text)`` fields again, as its variant sees them.

        A variant's own text for a field, even an empty one, replaces the
        footprint's; every other field shows the footprint's own. That is how
        KiCad resolves a field for a variant.
        """
        board = self.board_session.read_board()
        result = []
        for target in targets:
            state = _component(board, target).states[target.variant_name]
            result.append(
                tuple((name, record.text) for name, record in state.fields.items())
            )
        return tuple(result)

    @staticmethod
    def _same_assembly(
        current: BoardVariantSnapshot, captured: BoardVariantSnapshot
    ) -> bool:
        """Ignore KiCad's bookkeeping timestamp and editor's active variant."""
        return (current.board_token, current.variants, current.components) == (
            captured.board_token,
            captured.variants,
            captured.components,
        )

    def refresh(self) -> BoardVariantSnapshot:
        """Publish one native snapshot, retaining failure as an explicit state."""
        self._check_board()
        try:
            snapshot = self.read()
        except Exception:
            self.reliable = False
            raise
        self.snapshot = snapshot
        self.reliable = True
        return snapshot

    def require_editable(self) -> None:
        """Reject unsafe editing, including reentrant actions during generation."""
        self._check_board()
        if self.generating:
            raise VariantSessionError("Finish generation before editing variants.")
        if not self.reliable:
            raise VariantSessionError(
                "Variant data is unavailable. Refresh before editing or generating."
            )

    def _targets(
        self, board: BoardSnapshot, edits: Sequence[VariantEdit]
    ) -> list[ComponentRecord]:
        """Return each edit's footprint in ``board``, refusing an edit gone stale.

        An edit made for another board, or for a footprint or a variant the
        board no longer has, is stale. So is one whose target the matrix now
        reads at another revision: the footprint, the variant, the
        footprint's placement or its pads changed since. A board the matrix
        cannot show, as one whose footprints share a UUID or a reference, is
        refused.
        """
        shown = assembly_snapshot(board, self.cache.board_id)
        result = []
        for edit in edits:
            target = edit.target
            if (target.board_id, target.board_token) != (
                self.cache.board_id,
                board.info.board_token,
            ):
                raise StaleVariantTarget(
                    "The edit belongs to a different board lifetime"
                )
            component = _component(board, target)
            if (
                shown.get(target.component_id, target.variant_name).source_revision
                != target.source_revision
            ):
                raise stale_target(component.reference)
            result.append(component)
        return result

    def _component_edits(self, edits: Sequence[VariantEdit]) -> list[ComponentEdit]:
        """Turn matrix edits into the backend's, from the board as it now reads."""
        board = self.board_session.read_board()
        return [
            component_edit(component, edit)
            for component, edit in zip(self._targets(board, edits), edits)
        ]

    def apply(
        self, edits: Sequence[VariantEdit], label: str = EDIT_LABEL
    ) -> BoardVariantSnapshot:
        """Write the edits as one undo step, then show the board as it reads after it.

        ``label`` says what the batch does, in the words the user chose it by.
        A batch that changes nothing is not written. Every target is checked
        against the board as it reads before the write, and again inside the
        undo step before the first setter. Each edit quotes the revision the
        backend read, so the backend refuses one whose footprint changes
        after that. Whatever stops it is raised, in the backend's words; the
        matrix is read again first, so it shows the board as it is. A board that can't be read back once the
        batch is written raises ReadAfterWriteFailed, and editing waits for
        the next good read.
        """
        self.require_editable()

        def check(board: BoardSnapshot) -> None:
            self._targets(board, edits)

        try:
            board = self.board_session.write(
                label, self._component_edits(edits), check=check
            )
        except Exception:
            # The backend has put back whatever it wrote; reading again
            # shows whether it could, and never replays an edit.
            try:
                self.refresh()
            except Exception:
                self.reliable = False
            raise
        try:
            self.snapshot = assembly_snapshot(board, self.cache.board_id)
        except Exception as error:
            self.reliable = False
            raise ReadAfterWriteFailed(
                f"The change was written, but the board could not be read back: "
                f"{error}. Refresh before editing again."
            ) from error
        return self.snapshot

    def variant_label(self, name: str) -> str:
        """Return KiCad's name for a variant, which for the base is its own word."""
        return {item.name: item.label for item in self.snapshot.variants}.get(
            name, name
        )

    def begin_assignment(self, targets: Sequence[VariantTarget]) -> AssignmentSession:
        """Capture an explicit one-variant batch independently of grid focus."""
        self.require_editable()
        if not targets or len({target.variant_name for target in targets}) != 1:
            raise VariantSessionError(
                "Select components within one variant for assignment."
            )
        self._serial += 1
        self._assignment = AssignmentSession(self._serial, tuple(targets))
        return self._assignment

    def accept_assignment(self, context: Any) -> AssignmentSession:
        """Reject queued events from a replaced or unrelated assignment window."""
        self.require_editable()
        if not isinstance(context, AssignmentSession) or context != self._assignment:
            raise VariantSessionError(
                "This assignment session was replaced. Select the part again."
            )
        return context

    def set_output_variant(self, name: str) -> None:
        """Persist only a user's explicit, validated output choice."""
        self.require_editable()
        if name not in {variant.name for variant in self.snapshot.variants}:
            raise VariantSessionError(
                "Output variant is unavailable. Choose an existing variant."
            )
        self.cache.set_output_variant(name)
        self.output_variant = name

    def begin_generation(self) -> tuple[BoardVariantSnapshot, str]:
        """Capture one source for every output artifact and freeze mutations."""
        self.require_editable()
        self.refresh()
        if self.output_variant not in {
            variant.name for variant in self.snapshot.variants
        }:
            raise VariantSessionError(
                "Output variant is unavailable. Choose an existing variant."
            )
        self._generation_snapshot = self.snapshot
        self.generating = True
        return self.snapshot, self.output_variant

    def validate_generation(self) -> BoardSnapshot:
        """Return the board, read again; raise once its assembly changed since capture.

        That stops publication after a hook or an edit in the PCB editor
        changed the source.
        """
        self._check_board()
        if not self.generating or self._generation_snapshot is None:
            raise VariantSessionError("No variant generation is active.")
        board = self.board_session.read_board()
        current = assembly_snapshot(board, self.cache.board_id)
        captured = self._generation_snapshot
        # KiCad's monotonically increasing timestamp also changes for legitimate
        # zone preparation. Compare complete assembly state; Fabrication guards
        # auxiliary origin, pad geometry, and serialized plot content separately.
        if not self._same_assembly(current, captured):
            raise VariantSessionError(
                "The PCB or its variants changed during generation. Generate again from the refreshed board."
            )
        return board

    def end_generation(self) -> None:
        """Release the operation lock without changing output or edit focus."""
        self.generating = False
        self._generation_snapshot = None

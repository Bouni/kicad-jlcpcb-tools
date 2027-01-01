"""The board backend over KiCad's SWIG bindings, for KiCad 7 to 10.

It reaches KiCad through the ``pcbnew`` module its caller passes in, and
the records it returns hold no SWIG object.
"""

from collections.abc import Callable, Collection, Sequence
import logging
from pathlib import Path
from typing import Any, Optional

from .. import (
    BOARD_UNREAD,
    BackendError,
    BoardChanged,
    BoardLock,
    BoardUnread,
    Unsupported,
)
from ..guards import guarded, unguarded
from ..records import (
    BoardInfo,
    BoardLayers,
    BoardSnapshot,
    Capabilities,
    ComponentEdit,
    CopperFacts,
    CopperLand,
    CopperTrack,
    EmptyZone,
    GerberJob,
)
from .board_view import SwigBoardView, open_board_plotter
from .copper import read_copper_facts
from .dialects import select
from .fab import count_placeholders, export_drill, export_gerbers
from .layer_plots import SwigLayerPlotter
from .net_classes import read_net_classes
from .read import board_identity, read_info, read_layers, read_snapshot
from .selection import select_footprints
from .settings import project_name, settings_dir
from .write import apply_edits, edits_needed
from .zones import read_empty_zones, refill_zones, zones_filled

_LOGGER = logging.getLogger(__name__)

Commit = Callable[[Callable[[], None]], None]


class SavedBoard:
    """Use one loaded board for all native calls without replacing pcbnew.GetBoard."""

    def __init__(self, pcbnew: Any, path: Path) -> None:
        self._pcbnew = pcbnew
        self._board = pcbnew.LoadBoard(str(path.resolve(strict=True)))
        if self._board is None:
            raise BackendError(f"KiCad could not load the board: {path}")

    def GetBoard(self) -> Any:  # noqa: N802
        """Return the board this provider owns until it closes."""
        return self._board

    def __getattr__(self, name: str) -> Any:
        """Pass the remaining operations through to the native bindings."""
        return getattr(self._pcbnew, name)

    def close(self) -> None:
        """Release the board before its wx runtime shuts down."""
        self._board = None


class SwigBackend:
    """Read and edit the board supplied by KiCad or a SavedBoard.

    It speaks the dialect of the KiCad major ``pcbnew`` belongs to, chosen
    when it is made; a major with no dialect raises Unsupported.

    ``commit`` runs a write inside KiCad's action wrapper, which gives it
    one undo step and marks the board modified; the action plugin supplies
    it. Without one, writes run directly, as in standalone mode.

    ``lock`` is the board's lock, shared with the rest of the plugin; the
    backend checks it before every edit and trips it when a write can no
    longer be trusted. Without one, the backend keeps a lock of its own.
    """

    def __init__(
        self,
        pcbnew: Any,
        commit: Optional[Commit] = None,  # noqa: UP045
        *,
        lock: Optional[BoardLock] = None,  # noqa: UP045
    ) -> None:
        self._pcbnew = pcbnew
        self._dialect = select(pcbnew)
        self._commit = commit
        self.lock = lock if lock is not None else BoardLock()
        self.capabilities = Capabilities(
            str(pcbnew.GetMajorMinorVersion()), self._dialect.layer_plots
        )

    def _board(self) -> Any:
        """Return the editor's board, or raise BoardChanged when it has none."""
        board = self._pcbnew.GetBoard()
        if board is None:
            raise BoardChanged("The PCB editor no longer has an open board")
        return board

    def build_version(self) -> str:
        """Return KiCad's full version, for the log."""
        return str(self._pcbnew.GetBuildVersion())

    def settings_dir(self) -> str:
        """Return KiCad's user settings folder, or "" when KiCad gives none."""
        return settings_dir(self._pcbnew)

    def info(
        self,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> BoardInfo:
        """Identify the open board without reading its footprints."""
        with guarded(guard) as check:
            return read_info(self._board(), self._dialect, check)

    def snapshot(self) -> BoardSnapshot:
        """Read every footprint of the open board in every design variant it has.

        Raise BoardChanged when no board is open.
        """
        return read_snapshot(self._board(), self._dialect)

    def board_view(
        self,
        variant: str,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> SwigBoardView:
        """Copy the open board and switch the copy to one of its design variants."""
        if not self._dialect.holds_variants:
            raise Unsupported(f"KiCad {self._dialect.major} has no design variants")
        return SwigBoardView(self._board, self._pcbnew, variant, guard or unguarded)

    def layers(
        self,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> BoardLayers:
        """Read which layers the open board has and what it calls them."""
        with guarded(guard) as check:
            return read_layers(self._board(), check)

    def copper_facts(
        self,
        unplotted_layers: frozenset[str],
        wants_outline: Callable[[CopperTrack, Sequence[CopperLand]], bool],
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> CopperFacts:
        """Read the open board's copper as it is, without a copy of it."""
        if not self._dialect.padstacks:
            raise Unsupported(
                f"KiCad {self._dialect.major} does not say what copper a pad or "
                "via has on each layer"
            )
        with guarded(guard) as check:
            board = self._board()
            return read_copper_facts(
                board,
                read_net_classes(board, check),
                self._pcbnew,
                unplotted_layers,
                wants_outline,
                check,
            )

    def zones_filled(
        self,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> bool:
        """Read whether the open board's zones are filled, without copying it."""
        with guarded(guard):
            return zones_filled(self._board())

    def layer_plotter(
        self,
        theme: str,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> SwigLayerPlotter:
        """Plot a copy of the open board for images, as the editor shows it."""
        if not self._dialect.layer_plots:
            raise Unsupported(
                "Images of the board need KiCad 10 or newer. "
                f"This is KiCad {self.capabilities.kicad_version}."
            )
        return open_board_plotter(self._board, self._pcbnew, theme, guard or unguarded)

    def export_gerbers(self, directory: str, job: GerberJob) -> None:
        """Plot layers of the open board as it is, without a copy of it."""
        export_gerbers(self._board(), self._pcbnew, directory, job)

    def export_drill(self, directory: str) -> None:
        """Write the open board's drill files and their maps."""
        export_drill(self._board(), self._pcbnew, directory)

    def project_name(self) -> Optional[str]:  # noqa: UP045
        """Name the project KiCad has loaded for the open board."""
        board = self._pcbnew.GetBoard()
        return None if board is None else project_name(self._pcbnew, board)

    def save(self) -> None:
        """Save the open board to its file, with its project."""
        board = self._board()
        file_name = str(board.GetFileName())
        if not board.Save(file_name):
            raise BackendError(f"KiCad did not save {file_name}")

    def run_drc(self, report_path: str) -> None:
        """Run KiCad's design rule check on the open board, and write its report."""
        pcbnew = self._pcbnew
        # KiCad 9.0.1 renamed the unit.
        name = (
            "EDA_UNITS_MM"
            if hasattr(pcbnew, "EDA_UNITS_MM")
            else "EDA_UNITS_MILLIMETRES"
        )
        units = getattr(pcbnew, name)
        if not pcbnew.WriteDRCReport(self._board(), report_path, units, False):
            raise BackendError("WriteDRCReport returned failure")

    def count_order_number_placeholders(self) -> int:
        """Count order and serial number placeholders on either silkscreen."""
        return count_placeholders(self._board(), self._pcbnew)

    def save_prepared_board(self, path: Path) -> None:
        """Write a new, private DRC input with the current fills and no project save."""
        board = self._board()
        # The raw writer skips project synchronization. Check the destination
        # in Python first since native I/O errors can abort the interpreter.
        with path.open("xb"):
            pass
        manager = getattr(self._pcbnew, "PCB_IO_MGR", None) or self._pcbnew.IO_MGR
        manager.Save(manager.KICAD_SEXP, str(path), board)
        if not path.stat().st_size:
            raise BackendError(f"KiCad could not write the prepared board: {path}")

    def refill_zones(self) -> None:
        """Fill the open board's zones, once the lock admits the board."""
        with self.lock.watch():
            self.lock.check()
            board = self._board()
            self.lock.admit(board_identity(board))
        refill_zones(board, self._pcbnew)

    def empty_zones(self) -> tuple[EmptyZone, ...]:
        """Find the open board's zones that have a copper layer without copper."""
        return read_empty_zones(self._board(), self._pcbnew)

    def select(self, keys: Collection[str]) -> None:
        """Select footprints in the PCB editor, in place of what it has selected."""
        select_footprints(self._board(), self._pcbnew, keys)

    def edits_needed(self, edits: Sequence[ComponentEdit]) -> bool:
        """Check a batch against the board without writing anything."""
        with self.lock.watch():
            self.lock.check()
            return edits_needed(self._board(), self._dialect, edits)

    def apply(
        self,
        label: str,
        edits: Sequence[ComponentEdit],
        check: Optional[Callable[[BoardSnapshot], None]] = None,  # noqa: UP045
    ) -> BoardSnapshot:
        """Write a batch inside KiCad's action wrapper, then read the board again.

        The whole batch is checked against the board before KiCad opens an
        undo step, so a batch the board refuses, or one that changes
        nothing, opens none. Inside the step the lock is asked again, the
        caller's ``check`` sees the board as it reads there, and the
        footprints are checked again, all before the first setter, since
        any of them can change in between. A read that fails once the
        step is kept, even because the editor no longer has the board or has
        another one, raises BoardUnread. That, a write that cannot be
        undone, or any board refusal trips the lock, so no later edit is
        worked out from what was read before it.
        """
        with self.lock.watch():
            self.lock.check()
            board = self._board()
            if not edits_needed(board, self._dialect, edits):
                return self.snapshot()
            edited = board_identity(board)

            def write() -> None:
                with self.lock.watch():
                    self.lock.check()
                    if check is not None:
                        check(self.snapshot())
                    apply_edits(self._board(), self._dialect, self._pcbnew, edits)

            if self._commit is None:
                write()
            else:
                self._commit(write)
            try:
                if board_identity(self._board()) != edited:
                    raise BoardChanged("The PCB editor now has another board")
                snapshot = self.snapshot()
            except Exception as error:
                raise BoardUnread(f"{BOARD_UNREAD} ({error})") from error
            # A failed redraw cannot undo a write that was checked and kept.
            try:
                self._pcbnew.Refresh()
            except Exception as error:
                _LOGGER.warning("Unable to redraw the PCB after %s: %s", label, error)
            return snapshot

"""Reach the open KiCad board through one interface, whichever way KiCad offers.

Shared code reads the board through ``BoardBackend`` and sees only the
immutable records in ``records``; ``fake`` holds a board in memory for
tests. The ``swig`` package implements the interface over KiCad's SWIG
bindings, and writes edits inside KiCad's undo step. ``BoardLock`` says
whether the board may still be trusted, for every reader and editor of
it. Other code still works on SWIG objects, among them DRC and the editor's
selection, until later changes move it behind the interface.
"""

from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from typing import Optional, Protocol

from .records import (
    BoardInfo,
    BoardLayer,
    BoardLayers,
    BoardSnapshot,
    Capabilities,
    ComponentEdit,
    ComponentRecord,
    ComponentState,
    CopperFacts,
    CopperLand,
    CopperTrack,
    CoupledNets,
    CourtyardShape,
    EmptyZone,
    FieldRecord,
    GerberJob,
    GerberLayer,
    NetClassFacts,
    NetClassMembership,
    NetClassSettings,
    PadRecord,
    VariantDefinition,
    VariantRecord,
    component_state,
    default_edit,
    footprint_keys,
    variant_edit,
)


class BackendError(RuntimeError):
    """A board operation could not be completed."""


class BoardChanged(BackendError):
    """The board was closed, or another board is open in its place."""


class BoardUnread(BoardChanged):
    """A batch was written and kept, but the board could not be read again.

    What the caller read before the write no longer shows the board, and an
    edit worked out from it could undo the write, so the board is refused as
    if it had changed. The backend trips its board lock, so an editor holding
    a read of its own, such as the variant matrix, cannot write from it
    either.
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
    """A failed write could not be undone; the backend trips its board lock.

    The board may hold part of the batch. Only reopening the plugin, after
    inspecting the board, clears this.
    """


class Unsupported(BackendError):
    """The running KiCad cannot do what was asked, or its major has no dialect."""


# What a backend says when a failed write could not be undone, and again for
# every edit it is asked for after that.
EDIT_RECOVERY_FAILED = (
    "Board edit recovery failed; reopen the plugin and inspect the board before editing"
)
# What the plugin says once the board it was opened for is gone or replaced.
# It stops part assignments.
BOARD_REPLACED_REASON = "The PCB was closed, replaced, or saved under another name."
BOARD_REPLACED = f"{BOARD_REPLACED_REASON} Reopen JLCPCB Tools."
BOARD_UNREAD = (
    "A board edit was applied to the open PCB, but the PCB could not be read "
    "again. Inspect the PCB and reopen JLCPCB Tools."
)


def untrusts_board(error: BaseException) -> bool:
    """Return whether the board is not trusted after this error.

    Those errors are BoardChanged, BoardUnread among them, and
    EditRecoveryFailed: each says what happened to the board, so a view
    shows it in its own words.
    """
    return isinstance(error, (BoardChanged, EditRecoveryFailed))


class BoardLock:
    """Whether the plugin may still trust the board it was opened for, and why not.

    One lock is shared by everything that reads or edits that board: the
    backend, the plugin's session and the variant matrix. Whichever first
    learns the board can no longer be trusted trips it: a write that could
    not be undone or read back, another board or none in the editor, or a
    board the plugin refuses. From then on every check refuses the board with
    that first reason, whatever the editor holds by then, since a board
    closed since, or back again, would hide that an edit landed. Only
    reopening the plugin, which makes a new lock, clears it.

    ``board_token`` names the board; a lock made without one is for the
    first board it admits.
    """

    def __init__(self, board_token: Optional[str] = None) -> None:  # noqa: UP045
        self.board_token = board_token
        self._reason: Optional[str] = None  # noqa: UP045

    @property
    def reason(self) -> Optional[str]:  # noqa: UP045
        """Return why the board is refused, or None while the lock is not tripped."""
        return self._reason

    @property
    def tripped(self) -> bool:
        """Return whether the board is refused until the plugin is reopened."""
        return self._reason is not None

    def trip(self, reason: str) -> None:
        """Refuse the board from now on; the first reason given is kept."""
        if self._reason is None:
            self._reason = reason

    def check(self) -> None:
        """Raise BoardChanged with the reason the lock was tripped for, if it was."""
        if self._reason is not None:
            raise BoardChanged(self._reason)

    def admit(self, board_token: str) -> None:
        """Check the lock, then that ``board_token`` names its board.

        Another board trips the lock.
        """
        self.check()
        if self.board_token is None:
            self.board_token = board_token
        if board_token != self.board_token:
            self.trip(BOARD_REPLACED)
            self.check()

    def note(self, error: BaseException) -> bool:
        """Trip the lock on an error after which the board is not trusted.

        Those are the errors ``untrusts_board`` names; the lock keeps the
        error's words, unless it was tripped already. Return whether the
        error was one of them.
        """
        if not untrusts_board(error):
            return False
        self.trip(str(error))
        return True

    @contextmanager
    def watch(self) -> Iterator[None]:
        """Note any error raised in the block, then let it go on."""
        try:
            yield
        except Exception as error:
            self.note(error)
            raise


class LayerPlotter(Protocol):
    """Plots the layers of a board, one at a time, for images of it.

    They are the layers as they were when the plotter was made, but a text
    variable of the project that changed since may show its new value: KiCad
    releases differ in that. A view's plotter needs the view, so it stops when
    the view is closed. Whoever asked for a plotter closes it.
    """

    @property
    def copper_layers(self) -> tuple[str, ...]:
        """The board's copper layers by KiCad's own names, from top to bottom."""
        ...

    @property
    def edges_nm(self) -> Optional[tuple[int, int, int, int]]:  # noqa: UP045
        """The box around the board's edges, x0, y0, x1, y1; None for no edges."""
        ...

    @property
    def extent_nm(self) -> Optional[tuple[int, int, int, int]]:  # noqa: UP045
        """The box around everything on the board, likewise; None for nothing."""
        ...

    def plot(self, layer: str) -> str:
        """Return one layer by itself as SVG text, in the plotter's color theme.

        ``layer`` is the name KiCad's board files give it. Texts are drawn as
        strokes, references and values included, without the drawing sheet.
        Coordinates are the board's own, in millimetres.

        Raise BoardChanged once the editor has another board or none,
        BackendError for a layer KiCad does not know or could not plot, and
        RuntimeError once the plotter is closed, or the view it plots.
        """
        ...

    def close(self) -> None:
        """Release what the plotter holds; closing again does nothing."""
        ...


class BoardOutput(Protocol):
    """A board that fabrication files are written from.

    The backend is one, for the open board as the editor shows it, and so is
    a view, for the variant it shows. On the backend each of these raises
    BoardChanged when no board is open, and on a view RuntimeError once it is
    closed. On a view all but ``layers`` raise BoardChanged too, once the
    editor has another board or none.
    """

    def layers(
        self,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> BoardLayers:
        """Return the board's layers, with the names it gives them.

        ``guard`` is the caller's, as for ``copper_facts``.
        """
        ...

    def copper_facts(
        self,
        unplotted_layers: frozenset[str],
        wants_outline: Callable[[CopperTrack, Sequence[CopperLand]], bool],
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> CopperFacts:
        """Read the board's copper, its nets' classes and what surrounds the copper.

        The context records leave out text and graphics that lie on none but
        ``unplotted_layers``, by the names KiCad's board files give layers.

        KiCad takes milliseconds to trace one arc, so ``wants_outline`` is
        asked about each arc, with all of the board's lands. One it declines
        comes without its outline.

        A view's net classes are the open board's as they are now, since a
        copy of a board can have lost its own.

        ``guard`` is the caller's, as for the backend's ``info``. It is called
        before the first read, before a collection gives its next item, and
        after everything KiCad answers, before that is used. Only what doesn't
        need the board any more is read without it, such as a net class.

        Raise BackendError when what KiCad answers can't be used for the facts,
        and Unsupported on a KiCad before 9, whose pads and vias do not say
        what copper they have on each layer. An error of KiCad's own can come
        out as it is.
        """
        ...

    def zones_filled(
        self,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> bool:
        """Say whether every copper zone is filled, with none marked to be again.

        A view tells it of the copper it copied, whatever happened to the open
        board since. ``guard`` is the caller's: it is called before the board is
        read, and after.
        """
        ...

    def layer_plotter(
        self,
        theme: str,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> LayerPlotter:
        """Plot the board's layers in KiCad's color theme of this name.

        KiCad falls back to its default theme for a name it does not know. The
        plots show the copper as last filled. Making a plotter can take seconds,
        so ask ``zones_filled`` first where that matters.

        ``guard`` is the caller's: it is called before the open board is read,
        between the steps of that, and after the last. A plotter it refuses is
        not made.

        Raise Unsupported on a KiCad before 10, and BackendError when the
        board cannot be copied.
        """
        ...

    def export_gerbers(self, directory: str, job: GerberJob) -> None:
        """Plot each layer of the job into ``<board>-<suffix>.gbr``.

        The files are Gerber X2 with net attributes, measured from the drill
        and place file origin, without the drawing sheet or drill marks. A
        copper layer leaves out the pads of unplated holes. A job may name a
        layer the board does not have. Raise BackendError for a name that is
        not one of KiCad's, before anything is written, and when a layer could
        not be plotted; files written before that one stay.
        """
        ...

    def export_drill(self, directory: str) -> None:
        """Write Excellon drill files and a map of each.

        They are metric and measured from the drill and place file origin,
        with plated and unplated holes in files of their own. Raise
        BackendError when KiCad could not write them all; a drill file left in
        ``directory`` by an earlier export can hide that.
        """
        ...


class BoardView(BoardOutput, Protocol):
    """The open board as it was when the view was made, showing one design variant.

    The PCB editor goes on showing the variant it showed. Whoever asked for
    the view closes it.
    """

    @property
    def variant(self) -> str:
        """The design variant it shows, "" being Default."""
        ...

    @property
    def closed(self) -> bool:
        """Whether the view has been closed."""
        ...

    def close(self) -> None:
        """Release what the view holds; closing again does nothing."""
        ...

    def board_changed(self) -> bool:
        """Return whether the board has been edited since the view was made.

        Raise BoardChanged once the editor has another board open, or none.
        """
        ...

    def text_variables_changed(self) -> bool:
        """Return whether the project's text variables changed since the view was made.

        Raise BoardChanged once the editor has another board open, or none, and
        RuntimeError once the view is closed.
        """
        ...


class BoardBackend(BoardOutput, Protocol):
    """The board operations shared code may use.

    ``lock`` is the board's lock. The backend trips it as ``apply`` says,
    and the plugin's session uses this same lock, so the two always refuse
    the board together.

    ``capabilities`` says what the running KiCad can do for the plugin.
    """

    lock: BoardLock
    capabilities: Capabilities

    def build_version(self) -> str:
        """Return KiCad's full version, for the log: "10.0.8", whatever board is open."""
        ...

    def settings_dir(self) -> str:
        """Return KiCad's user settings folder, or "" when KiCad gives none.

        It holds KiCad's preferences and color themes, and needs no open board.
        """
        ...

    def info(
        self,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> BoardInfo:
        """Identify the open board without reading its footprints.

        KiCad may run other code while it answers, and that code can release
        the board. ``guard`` is called before anything else and after every
        read, and raises when the caller may not read the board any more. What
        it raises comes out as it is, also in place of an error of the read it
        follows, since a released board can answer with any.

        Raise BoardChanged when no board is open.
        """
        ...

    def snapshot(self) -> BoardSnapshot:
        """Read every footprint of the open board.

        Raise BoardChanged when no board is open.
        """
        ...

    def board_view(
        self,
        variant: str,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> BoardView:
        """Show the open board as ``variant`` has it, "" being the Default variant.

        Default is a view of its own as well, since the editor may be showing
        another variant.

        ``guard`` is the caller's, as for ``info``: it is called before the
        open board is read, between the steps of that, and after the last. A
        view it refuses is not made.

        Raise BoardChanged when no board is open, Unsupported on a KiCad
        without design variants or for a board whose custom rules give a pad
        different solder mask or paste margins on its two sides, or vias
        without tenting different mask margins, and BackendError when the
        board has no such variant or cannot be copied.
        """
        ...

    def refill_zones(self) -> None:
        """Fill every zone of the open board again, and redraw it.

        KiCad gives it no undo step. It writes to the board, so the lock is
        asked first: raise BoardChanged when it refuses the board, or no board
        is open. Raise BackendError when KiCad could not fill them; some may
        have been filled by then.
        """
        ...

    def project_name(self) -> Optional[str]:  # noqa: UP045
        """Name the project KiCad has loaded for the open board.

        It is normally named after the board, but a board saved under another
        name still belongs to the project that loaded it, and KiCad opens and
        locks that project's schematic. None when no board is open, or when
        the board's folder has no project file, or more than one, that KiCad
        loaded for it; callers then go by the board's name.
        """
        ...

    def save(self) -> None:
        """Save the open board to its file, with its project.

        Raise BoardChanged when no board is open, and BackendError when KiCad
        did not save it.
        """
        ...

    def run_drc(self, report_path: str) -> None:
        """Run KiCad's design rule check on the open board, and write its report.

        It is KiCad's own text report, in millimetres. Raise BoardChanged when
        no board is open, and BackendError when KiCad could not run the check.
        """
        ...

    def count_order_number_placeholders(self) -> int:
        """Count silkscreen order text, barcode squares and serial rectangles."""
        ...

    def empty_zones(self) -> tuple[EmptyZone, ...]:
        """Return the open board's zones that have a copper layer without copper.

        They are as last filled, in board order. Rule areas are not among
        them. Raise BoardChanged when no board is open.
        """
        ...

    def select(self, keys: Collection[str]) -> None:
        """Select footprints in the PCB editor, in place of what it has selected.

        ``keys`` are those of a snapshot; one no longer on the board is left
        out. Raise BoardChanged when no board is open.
        """
        ...

    def edits_needed(self, edits: Sequence[ComponentEdit]) -> bool:
        """Check a batch without writing; return whether it changes the board.

        Raise EditRejected for a batch no backend may write and StaleTarget
        when a footprint changed since the state its edit quotes. ``apply``
        makes the same check before it writes, so a caller asks first only
        to do something before a write, never to spare one.
        """
        ...

    def apply(
        self,
        label: str,
        edits: Sequence[ComponentEdit],
        check: Optional[Callable[[BoardSnapshot], None]] = None,  # noqa: UP045
    ) -> BoardSnapshot:
        """Write a batch as one undo step, check it, and read the board again.

        ``label`` says what the batch does, in the words the user chose the
        action by. The whole batch is checked before anything is written; a
        write that fails is undone. A batch that changes nothing is not
        written: KiCad marks the board modified for every action it wraps,
        so none is opened and no undo step is made. Raise EditRejected or
        StaleTarget with nothing written, EditRecoveryFailed when a failed
        write could not be undone, and BoardUnread when the write was kept
        but the board could not be read again, which includes finding
        another board, or none, in its place: the batch landed all the same.
        Those two, and any BoardChanged this or ``edits_needed`` raises, trip
        the backend's ``BoardLock``; from then on both raise BoardChanged
        with the lock's reason.

        Inside the undo step, before the first footprint is written, the
        lock is asked again, so one tripped since the batch was checked
        writes nothing, and ``check``, when given, is called with the board
        as it reads there. Whatever it raises stops the batch with nothing
        written: a caller whose edits rest on more than the footprints'
        revisions checks it there.
        """
        ...


__all__ = [
    "BOARD_REPLACED",
    "BOARD_REPLACED_REASON",
    "BOARD_UNREAD",
    "EDIT_RECOVERY_FAILED",
    "BackendError",
    "BoardBackend",
    "BoardChanged",
    "BoardInfo",
    "BoardLayer",
    "BoardLayers",
    "BoardLock",
    "BoardOutput",
    "BoardSnapshot",
    "BoardUnread",
    "BoardView",
    "Capabilities",
    "ComponentEdit",
    "ComponentRecord",
    "ComponentState",
    "CopperFacts",
    "CopperLand",
    "CopperTrack",
    "CoupledNets",
    "CourtyardShape",
    "EditRecoveryFailed",
    "EditRejected",
    "EmptyZone",
    "FieldRecord",
    "GerberJob",
    "GerberLayer",
    "LayerPlotter",
    "NetClassFacts",
    "NetClassMembership",
    "NetClassSettings",
    "PadRecord",
    "StaleTarget",
    "Unsupported",
    "VariantDefinition",
    "VariantRecord",
    "component_state",
    "default_edit",
    "footprint_keys",
    "untrusts_board",
    "variant_edit",
]

"""Show the open board as one design variant, in a detached copy of it.

Selecting a variant on the open board would change what the PCB editor shows.
Here the board's content is parsed into a board of its own, and that one is
switched to the variant.
"""

from collections.abc import Callable
import hashlib
import re
from typing import Any, Optional
import weakref

from .. import BOARD_REPLACED, BackendError, BoardChanged
from ..records import BoardLayers, GerberJob
from .fab import export_drill, export_gerbers
from .read import board_identity, read_layers, unguarded

# KiCad's reader refuses a line of this many bytes, its line end included.
_LINE_LIMIT = 16_000_000
_QUOTED = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"', re.DOTALL)


def _digest(content: str) -> str:
    """Identify a board's written content."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _own(board: Any) -> None:
    """Release a borrowed native board exactly once with its Python proxy."""
    if board.thisown or hasattr(board, "_jlcpcb_release"):
        return
    # SWIG 4's borrowed-to-owned promotion does not retain its type registry,
    # but destruction decrements it. Repeated thisown=True copies eventually
    # break all native wrappers. Keep thisown false and call native deletion
    # explicitly; the callback retains the pointer, never the proxy itself.
    board._jlcpcb_release = weakref.finalize(
        board, type(board).__swig_destroy__, board.this
    )


def _release(board: Any) -> None:
    """Release a parser-owned borrowed allocation through its existing owner."""
    release = getattr(board, "_jlcpcb_release", None)
    if callable(release):
        release()


def _broken_into_lines(content: str) -> str:
    """Break a line wherever one item follows another, but not in quoted text."""
    pieces, end = [], 0
    for quoted in _QUOTED.finditer(content):
        pieces.append(content[end : quoted.start()].replace(")(", ")\n("))
        pieces.append(quoted.group())
        end = quoted.end()
    pieces.append(content[end:].replace(")(", ")\n("))
    return "".join(pieces)


def _parse_board(content: str, name: str, pcbnew: Any) -> Any:
    """Parse content this KiCad wrote into a board of its own; errors cite ``name``."""
    # KiCad can abort on malformed input. Never use this for arbitrary user files.
    # It aborts on a line over its limit too, and writes most of a board as one.
    content = _broken_into_lines(content)
    if any(len(line) + 1 >= _LINE_LIMIT for line in content.encode().split(b"\n")):
        raise BackendError(
            "The board holds an item too long for KiCad to read back from a copy"
        )
    reader = pcbnew.STRING_LINE_READER(content, name)
    board = pcbnew.PCB_IO_KICAD_SEXPR().DoLoad(reader, None, None, None, 0)
    if board is None:
        raise BackendError("KiCad could not read back the copy of the board")
    _own(board)
    return board


def _board_content(
    board: Any, pcbnew: Any, guard: Callable[[], None] = unguarded
) -> str:
    """Format a board without synchronizing its project or font files.

    ``guard`` runs before every read of the board.
    """
    header = (
        f"(kicad_pcb (version {int(pcbnew.SEXPR_BOARD_FILE_VERSION)}) "
        f'(generator "pcbnew") (generator_version "{pcbnew.GetMajorMinorVersion()}")'
    )
    # BOARD() creates/replaces scripting projects and is unavailable inside
    # PCB Editor. Parse a trusted empty board instead; it has no project.
    context = _parse_board(header + ")", "empty formatting context", pcbnew)
    guard()
    context.SetCopperLayerCount(board.GetCopperLayerCount())
    guard()
    enabled = board.GetEnabledLayers()  # The board's own set, not a copy of it.
    guard()
    context.SetEnabledLayers(enabled)
    guard()
    for layer in enabled.Seq():
        guard()
        context.SetLayerName(layer, board.GetLayerName(layer))

    # KiCad 10's formatter retains a board for layer names/copper count and
    # group validation. Initialize it on the disposable context because
    # FormatBoardToFormatter also adds/removes embedded fonts. Format then
    # writes the actual source, rebuilding group membership from that source.
    writer = pcbnew.PCB_IO_KICAD_SEXPR()
    discarded = pcbnew.STRING_FORMATTER()
    writer.FormatBoardToFormatter(discarded, context)
    formatter = pcbnew.STRING_FORMATTER()
    writer.SetOutputFormatter(formatter)
    guard()
    writer.Format(board)
    return header + formatter.GetString() + ")"


def _text_variables(clone: Any) -> tuple[tuple[str, str], ...]:
    """Read live project variables through the clone without changing the source."""
    clone.SynchronizeProperties()
    return tuple(
        sorted(
            (str(key), str(value)) for key, value in dict(clone.GetProperties()).items()
        )
    )


def _copy_board(
    source: Any, content: str, pcbnew: Any, variant: str, guard: Callable[[], None]
) -> Any:
    """Parse a board's content into a copy of it switched to ``variant``.

    ``guard`` runs before every read of the source, and before the copy is
    given its project.
    """
    clone = _parse_board(content, "copy of the board", pcbnew)
    try:
        clone.SetCurrentVariant(variant)
        if str(clone.GetCurrentVariant()) != variant:
            raise BackendError(f"KiCad could not select design variant {variant!r}")
        # Opening a board works out what its copper joins; parsing one does not.
        # KiCad goes by that to plot the land of a via or pad that drops its
        # unused ones, and would leave out each land only a track joins.
        if not clone.BuildConnectivity():
            raise BackendError("KiCad could not work out what the copy's copper joins")
        guard()
        clone.SetFileName(source.GetFileName())
        guard()
        project = source.GetProject()
        guard()
        if project is not None:
            # Reference-only attachment preserves native variant/project text
            # without replacing shared project settings. Never reattach.
            clone.SetProject(project, True)
        return clone
    except BaseException:
        _release(clone)
        raise


class SwigBoardView:
    """The open board as it was when the view was made, showing one design variant.

    The copy borrows the open board's project, which KiCad frees with that
    board. So plotting and the two checks refuse once the editor has another
    board or none, and so does making the view.

    ``guard`` runs before every read of the open board and after the last.
    """

    def __init__(
        self,
        open_board: Callable[[], Any],
        pcbnew: Any,
        variant: str,
        guard: Callable[[], None],
    ) -> None:
        self._open_board = open_board
        self._pcbnew = pcbnew
        guard()
        source = open_board()
        self._source_identity = board_identity(source, guard)
        content = _board_content(source, pcbnew, guard)
        self._source_digest = _digest(content)
        clone = _copy_board(source, content, pcbnew, variant, guard)
        try:
            self._source(guard)
            self._shown_variables = _text_variables(clone)
            guard()
        except BaseException:
            _release(clone)
            raise
        self._clone: Optional[Any] = clone

    @property
    def board(self) -> Any:
        """Return KiCad's copy; raise RuntimeError once the view is closed."""
        if self._clone is None:
            raise RuntimeError("The board view is closed.")
        return self._clone

    @property
    def closed(self) -> bool:
        """Whether the copy has been released."""
        return self._clone is None

    def close(self) -> None:
        """Release the copy; closing again does nothing."""
        clone, self._clone = self._clone, None
        if clone is not None:
            _release(clone)

    def layers(self) -> BoardLayers:
        """Read which layers the copy has, which are the open board's."""
        return read_layers(self.board)

    def export_gerbers(self, directory: str, job: GerberJob) -> None:
        """Plot layers of the copy, with the variant's text and parts."""
        self._source()
        export_gerbers(self.board, self._pcbnew, directory, job)

    def export_drill(self, directory: str) -> None:
        """Write the copy's drill files and their maps."""
        self._source()
        export_drill(self.board, self._pcbnew, directory)

    def _source(self, guard: Callable[[], None] = unguarded) -> Any:
        """Return the board the view copied; raise BoardChanged if it is not open."""
        guard()
        board = self._open_board()
        if board_identity(board, guard) != self._source_identity:
            raise BoardChanged(BOARD_REPLACED)
        return board

    def board_changed(self) -> bool:
        """Return whether the board has been edited since the view copied it."""
        content = _board_content(self._source(), self._pcbnew)
        return _digest(content) != self._source_digest

    def text_variables_changed(self) -> bool:
        """Return whether the project's text variables differ from those the view shows."""
        self._source()
        return _text_variables(self.board) != self._shown_variables

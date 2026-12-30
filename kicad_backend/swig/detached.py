"""Parse text KiCad wrote into a board of its own, away from the PCB editor's.

The public BOARD() helper returns null inside KiCad's PCB editor. The raw native
file plugin can allocate a board without that helper's editor/project side
effects.

SWIG 4.4.1 does not balance its type-registry capsule reference count when a
borrowed pointer is promoted with ``thisown = True``. Keep the loader's original
ownership unchanged: explicitly destroy borrowed allocations and let originally
owned wrappers clean themselves up. Never use this owner for the editor's board.
"""

from collections.abc import Callable
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import TracebackType
from typing import Any, Optional

from .. import BackendError

_MINIMAL_BOARD = """(kicad_pcb (version 20240108) (generator "pcbnew")
  (general (thickness 1.6)) (paper "A4")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (setup (pad_to_mask_clearance 0)))
"""
# Keep otherwise-unmatched quotes as tokens so validation can reject them.
_TOKENS = re.compile(r'"(?:\\.|[^"\\])*"|[()]|[^\s()"]+|"')


class BoardCopyError(BackendError):
    """Report a snapshot capability, freshness, or native serialization failure."""


class NativeBoardOwner:
    """Own one detached parser allocation, not any editor-owned board.

    ``destroy`` must be the binding's exported BOARD destructor. A borrowed
    wrapper remains borrowed throughout its lifetime. Callers must release all
    dependent native plotters before closing, and must not retain board aliases
    outside the scope. There is deliberately no native finalizer at Python
    shutdown: all users must close explicitly or use a context manager.
    """

    def __init__(self, board: Any, destroy: Callable[[Any], None]) -> None:
        """Retain a newly allocated board with its initial SWIG ownership."""
        if not callable(destroy):
            raise TypeError("A native board destructor is required.")
        self._python_owned = bool(board.thisown)
        self._board: Optional[Any] = board
        self._destroy = destroy

    @property
    def board(self) -> Any:
        """Return the native board only while its allocation is alive."""
        if self._board is None:
            raise RuntimeError("The detached board snapshot is closed.")
        return self._board

    @property
    def closed(self) -> bool:
        """Whether this owner has relinquished its allocation."""
        return self._board is None

    def close(self) -> None:
        """Release exactly once; leave initially owned wrappers to Python."""
        board = self._board
        if board is None:
            return
        # Invalidate before invoking native deletion so even an exception cannot
        # cause a second delete. The raw borrowed wrapper's pointer is not reset
        # by every SWIG build and must never be read after this call.
        self._board = None
        if not self._python_owned:
            self._destroy(board)

    def __enter__(self) -> Any:
        """Expose the native allocation for one bounded scope."""
        return self.board

    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc_value: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        """Release after success or failure without suppressing the failure."""
        self.close()


def native_io(pcbnew_module: Any) -> Any:
    """Require the raw file plugin rather than stateful global load helpers."""
    factory = getattr(pcbnew_module, "PCB_IO_KICAD_SEXPR", None)
    if factory is None:
        raise BoardCopyError("This KiCad version cannot safely snapshot a board.")
    result = factory()
    if not callable(getattr(result, "LoadBoard", None)):
        raise BoardCopyError("This KiCad version cannot safely snapshot a board.")
    return result


def load_document(document: str, pcbnew_module: Any) -> NativeBoardOwner:
    """Reparse native geometry with explicit, balanced allocation cleanup."""
    owner = None
    try:
        io = native_io(pcbnew_module)
        destroy = getattr(
            getattr(pcbnew_module, "BOARD", None), "__swig_destroy__", None
        )
        if not callable(destroy):
            raise BoardCopyError(
                "This KiCad version cannot safely release a board snapshot."
            )
        with TemporaryDirectory(prefix="jlcpcb-impedance-board-") as directory:
            path = Path(directory) / "snapshot.kicad_pcb"
            path.write_text(document, encoding="utf-8")
            # Never use pcbnew.LoadBoard: it loads projects and changes globals.
            board = io.LoadBoard(str(path), None)
            if board is None:
                raise BoardCopyError("KiCad returned an empty board snapshot.")
            # No append target means a newly allocated BOARD. Never promote its
            # wrapper: SWIG 4.4.1 then unbalances the global type registry.
            owner = NativeBoardOwner(board, destroy)
            return owner
    except BaseException as error:
        if owner is not None:
            owner.close()
        if isinstance(error, BoardCopyError) or not isinstance(error, Exception):
            raise
        raise BoardCopyError(
            f"Cannot load a detached board snapshot: {error}"
        ) from error


def empty_board(pcbnew_module: Any) -> NativeBoardOwner:
    """Return an empty detached snapshot owner for use in a context manager."""
    return load_document(_MINIMAL_BOARD, pcbnew_module)


def record_tokens(document: str, expected_root: str = "") -> list[str]:
    """Validate one native record, respecting quoted text and escaped delimiters."""
    tokens = _TOKENS.findall(document)
    if '"' in tokens:
        if tokens.index('"') != len(tokens) - 1:
            raise BoardCopyError("KiCad returned malformed snapshot text.")
        raise BoardCopyError("KiCad returned an incomplete snapshot record.")
    if len(tokens) < 3 or tokens[0] != "(":
        raise BoardCopyError("KiCad returned an incomplete snapshot record.")
    if expected_root and tokens[1] != expected_root:
        raise BoardCopyError("KiCad returned an invalid board snapshot root.")
    depth = 0
    for index, token in enumerate(tokens):
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
        if depth <= 0 and index != len(tokens) - 1:
            raise BoardCopyError("KiCad returned multiple snapshot roots.")
    if depth or tokens[-1] != ")":
        raise BoardCopyError("KiCad returned an incomplete snapshot record.")
    return tokens

"""Parse text KiCad wrote into a board of its own, away from the PCB editor's.

KiCad's ``BOARD()`` creates or replaces the project of a script, and gives none
inside the PCB editor. Its file reader allocates a board without either. Never
release a board of the editor's with this.
"""

from collections.abc import Iterator
from contextlib import contextmanager
import re
from typing import Any
import weakref

from .. import BackendError
from ..guards import Check, unguarded

_MINIMAL_BOARD = """(kicad_pcb (version 20240108) (generator "pcbnew")
  (general (thickness 1.6)) (paper "A4")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (setup (pad_to_mask_clearance 0)))
"""
# Keep otherwise-unmatched quotes as tokens so validation can reject them.
_TOKENS = re.compile(r'"(?:\\.|[^"\\])*"|[()]|[^\s()"]+|"')
# KiCad's reader refuses a line of this many bytes, its line end included.
_LINE_LIMIT = 16_000_000
_QUOTED = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"', re.DOTALL)


def own(board: Any) -> None:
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


def release(board: Any) -> None:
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


def parse_board(content: str, name: str, pcbnew: Any) -> Any:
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
    own(board)
    return board


@contextmanager
def empty_board(pcbnew: Any) -> Iterator[Any]:
    """Give a board without items or a project, to put settings on."""
    board = parse_board(_MINIMAL_BOARD, "empty board", pcbnew)
    try:
        yield board
    finally:
        release(board)


def copy_settings(source: Any, copy: Any, check: Check = unguarded) -> None:
    """Give a board another's settings, and its layers' names and types.

    What a getter returns can be the source's own object, so the source has to
    be there for the setter too.
    """
    for setting in ("DesignSettings", "PageSettings", "TitleBlock", "Properties"):
        setter = getattr(copy, "Set" + setting)
        check(setter(check(getattr(source, "Get" + setting)())))
    enabled = check(source.GetEnabledLayers())
    check(copy.SetEnabledLayers(enabled))
    for layer in tuple(check(enabled.Seq())):
        check(copy.SetLayerName(layer, check(source.GetLayerName(layer))))
        check(copy.SetLayerType(layer, check(source.GetLayerType(layer))))


def record_tokens(document: str, expected_root: str = "") -> list[str]:
    """Validate one native record, respecting quoted text and escaped delimiters."""
    tokens = _TOKENS.findall(document)
    if '"' in tokens:
        if tokens.index('"') != len(tokens) - 1:
            raise BackendError("KiCad returned malformed snapshot text.")
        raise BackendError("KiCad returned an incomplete snapshot record.")
    if len(tokens) < 3 or tokens[0] != "(":
        raise BackendError("KiCad returned an incomplete snapshot record.")
    if expected_root and tokens[1] != expected_root:
        raise BackendError("KiCad returned an invalid board snapshot root.")
    depth = 0
    for index, token in enumerate(tokens):
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
        if depth <= 0 and index != len(tokens) - 1:
            raise BackendError("KiCad returned multiple snapshot roots.")
    if depth or tokens[-1] != ")":
        raise BackendError("KiCad returned an incomplete snapshot record.")
    return tokens

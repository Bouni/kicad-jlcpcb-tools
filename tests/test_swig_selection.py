"""How the SWIG backend selects footprints in the PCB editor."""

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from .swig_doubles import Board, Footprint, editor
from .wx_harness import load_siblings


@pytest.fixture
def opened() -> Iterator[SimpleNamespace]:
    """Open a board with two footprints, and count the editor's redraws."""
    board = Board([Footprint("R1", uuid="a"), Footprint("R2", uuid="b")])
    pcbnew = editor(board)
    pcbnew.Refresh = MagicMock()
    with load_siblings("_swig_selection_tests", ("kicad_backend.swig",), {}) as loaded:
        backend = loaded["kicad_backend.swig"].SwigBackend(pcbnew)
        yield SimpleNamespace(backend=backend, board=board, pcbnew=pcbnew)


def _selected(board: Any) -> list[str]:
    return [footprint.uuid for footprint in board.footprints if footprint.selected]


def test_other_selected_items_are_deselected_too(opened: SimpleNamespace) -> None:
    """The editor's selection can hold tracks and texts."""
    track = MagicMock()
    opened.pcbnew.GetCurrentSelection = lambda: [track, opened.board.footprints[0]]

    opened.backend.select(["b"])

    track.ClearSelected.assert_called_once_with()
    assert _selected(opened.board) == ["b"]
    opened.pcbnew.Refresh.assert_called_once_with()


def test_a_selected_reference_does_not_stop_the_selection(
    opened: SimpleNamespace,
) -> None:
    """KiCad from 8 raises over a class its bindings lack, a footprint's text."""

    class Selection(list[Any]):
        def __iter__(self) -> Iterator[Any]:
            raise TypeError("Unsupported drawing class: PCB_FIELD")

    reference = MagicMock()
    opened.pcbnew.GetCurrentSelection = lambda: Selection([reference])

    opened.backend.select(["b"])

    reference.ClearSelected.assert_called_once_with()
    assert _selected(opened.board) == ["b"]


def test_a_footprint_a_script_selected_is_deselected_too(
    opened: SimpleNamespace,
) -> None:
    """It has the flag, but the editor's selection doesn't list it."""
    opened.board.footprints[0].SetSelected()

    opened.backend.select([])

    assert _selected(opened.board) == []
    opened.pcbnew.Refresh.assert_called_once_with()


def test_a_board_that_cannot_be_read_keeps_its_selection(
    opened: SimpleNamespace,
) -> None:
    """Nothing is deselected before the footprints to select are found."""
    opened.board.footprints[0].SetSelected()
    opened.board.GetFootprints = MagicMock(side_effect=RuntimeError("no footprints"))

    with pytest.raises(RuntimeError, match="no footprints"):
        opened.backend.select(["b"])

    assert _selected(opened.board) == ["a"]
    opened.pcbnew.Refresh.assert_not_called()

"""What every backend selects in the PCB editor."""

from collections.abc import Callable
from types import SimpleNamespace

import pytest

from .support import Board, Part

MakeBoard = Callable[..., Board]


def test_a_selection_replaces_the_one_before_it(board: MakeBoard) -> None:
    """Footprints go by their keys; no keys select nothing."""
    made = board([Part("R1"), Part("R2"), Part("R3")])
    r1, r2, r3 = (component.key for component in made.backend.snapshot().components)
    assert made.selected() == []

    made.backend.select([r1, r2])
    assert made.selected() == [r1, r2]
    made.backend.select([r3, r2])
    assert made.selected() == [r2, r3]
    made.backend.select([])
    assert made.selected() == []


def test_footprints_sharing_a_uuid_are_selected_one_by_one(board: MakeBoard) -> None:
    """A key tells them apart where the UUID cannot."""
    made = board([Part("R1"), Part("R2"), Part("R1", uuid_of="R1")])
    _first, _other, second = made.backend.snapshot().components

    made.backend.select([second.key])

    assert made.selected() == [second.key]


def test_a_footprint_no_longer_on_the_board_is_left_out(board: MakeBoard) -> None:
    """The view may still list one that was deleted since."""
    made = board([Part("R1"), Part("R2")])
    r1, r2 = (component.key for component in made.backend.snapshot().components)
    made.delete(r1)

    made.backend.select([r1, r2])

    assert made.selected() == [r2]


def test_nothing_is_selected_without_a_board(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """The editor can have closed it."""
    made = board([Part("R1")])
    made.close()

    with pytest.raises(backend_modules.api.BoardChanged):
        made.backend.select([])

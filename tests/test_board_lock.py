"""One lock per open board says whether the plugin may still trust it, and why not."""

from collections.abc import Iterator
from types import ModuleType

import pytest

from .wx_harness import load_siblings


@pytest.fixture
def api() -> Iterator[ModuleType]:
    """Load the backend interface, which holds the lock."""
    with load_siblings("_board_lock_tests", ("kicad_backend",), {}) as modules:
        yield modules["kicad_backend"]


def test_a_lock_passes_until_it_is_tripped(api: ModuleType) -> None:
    """An untripped lock admits the board it was made for."""
    lock = api.BoardLock("board")

    lock.check()
    lock.admit("board")
    assert not lock.tripped and lock.reason is None


def test_a_tripped_lock_keeps_the_first_reason(api: ModuleType) -> None:
    """A later failure cannot hide why the board was first refused."""
    lock = api.BoardLock("board")

    lock.trip(api.BOARD_UNREAD)
    lock.trip("The PCB editor no longer has an open board")

    assert lock.tripped and lock.reason == api.BOARD_UNREAD
    with pytest.raises(api.BoardChanged) as raised:
        lock.check()
    assert str(raised.value) == api.BOARD_UNREAD
    with pytest.raises(api.BoardChanged, match="could not be read"):
        lock.admit("board")


def test_another_board_trips_the_lock(api: ModuleType) -> None:
    """Once another board is seen, not even the first one is admitted again."""
    lock = api.BoardLock("board")

    with pytest.raises(api.BoardChanged) as raised:
        lock.admit("another board")

    assert str(raised.value) == api.BOARD_REPLACED
    with pytest.raises(api.BoardChanged, match="replaced"):
        lock.admit("board")


def test_a_lock_made_without_a_token_takes_the_first_board_it_admits(
    api: ModuleType,
) -> None:
    """The first board admitted is the one the lock is for."""
    lock = api.BoardLock()

    lock.admit("first")

    assert lock.board_token == "first"
    with pytest.raises(api.BoardChanged):
        lock.admit("second")


@pytest.mark.parametrize("kind", ["BoardChanged", "BoardUnread", "EditRecoveryFailed"])
def test_a_board_error_trips_the_lock(api: ModuleType, kind: str) -> None:
    """The errors after which the board is not trusted trip it, with their words."""
    lock = api.BoardLock("board")
    error = getattr(api, kind)("The PCB now contains variants.")

    with pytest.raises(getattr(api, kind)), lock.watch():
        raise error

    assert lock.reason == "The PCB now contains variants."
    assert lock.note(api.BoardChanged("The PCB editor no longer has an open board"))
    assert lock.reason == "The PCB now contains variants."


@pytest.mark.parametrize("kind", ["StaleTarget", "EditRejected", ""])
def test_an_error_that_leaves_the_board_as_it_was_does_not(
    api: ModuleType, kind: str
) -> None:
    """A refused batch or a failed file read says nothing about the board."""
    lock = api.BoardLock("board")
    error = (getattr(api, kind) if kind else OSError)("nothing was written")

    with pytest.raises(type(error)), lock.watch():
        raise error

    assert not lock.note(error)
    assert not lock.tripped

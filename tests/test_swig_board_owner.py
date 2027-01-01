"""Boards KiCad gave the plugin are freed once, against a model of SWIG's ownership."""

import gc
from types import SimpleNamespace
from typing import Any
import weakref

import pytest

from kicad_backend.swig.detached import own, release


class Allocation:
    """A board of KiCad's, which a Python proxy only points to."""

    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self.deleted = False


class NativeBoard:
    """Emulate SWIG 4.4.1's unbalanced borrowed-to-owned promotion behavior."""

    def __init__(self, runtime: Any, *, owned: bool = False) -> None:
        self.runtime = runtime
        self.this = Allocation(runtime)
        self._owned = owned
        if owned:
            runtime.capsule_references += 1

    @property
    def deleted(self) -> bool:
        """Return whether KiCad's board is gone."""
        return self.this.deleted

    @property
    def thisown(self) -> bool:
        """Read native wrapper ownership."""
        return self._owned

    @thisown.setter
    def thisown(self, owned: bool) -> None:
        """Match SWIG acquire/disown: no balancing capsule refcount change."""
        self._owned = owned

    def __del__(self) -> None:
        """Model wrapper destruction's capsule decref for any owned wrapper."""
        if self._owned:
            self.runtime.capsule_references -= 1
            self.__swig_destroy__(self.this)

    @staticmethod
    def __swig_destroy__(this: Allocation) -> None:
        """Match exported delete_BOARD: delete allocation without capsule decref."""
        if this.deleted:
            raise AssertionError("Native board deleted twice")
        this.deleted = True
        this.runtime.native_deletes += 1


def runtime() -> Any:
    """Represent the registry's module-owned reference and native allocations."""
    return SimpleNamespace(capsule_references=1, native_deletes=0)


def test_many_boards_leave_the_registry_alone_and_are_all_released() -> None:
    """Repeated copies cannot tear down the type metadata GetBoard() needs."""
    state = runtime()
    for _ in range(100):
        board = NativeBoard(state)
        own(board)
        assert board.thisown is False
        assert board.deleted is False
        release(board)
        assert board.deleted is True
        del board
    gc.collect()
    assert state.capsule_references == 1
    assert state.native_deletes == 100


def test_a_board_is_released_once() -> None:
    """Owning it again adds no second release, nor does releasing it again."""
    state = runtime()
    board = NativeBoard(state)
    own(board)
    own(board)
    release(board)
    release(board)
    del board
    gc.collect()
    assert state.native_deletes == 1


def test_a_board_nobody_refers_to_is_released() -> None:
    """A copy lost to an error is freed with its Python proxy."""
    state = runtime()
    board = NativeBoard(state)
    own(board)
    del board
    gc.collect()
    assert state.native_deletes == 1
    assert state.capsule_references == 1


def test_a_board_python_owns_is_left_to_python() -> None:
    """Bindings with %newobject balance their own capsule references."""
    state = runtime()
    board = NativeBoard(state, owned=True)
    reference = weakref.ref(board)
    own(board)
    release(board)
    assert board.thisown is True
    assert board.deleted is False
    del board
    gc.collect()
    assert reference() is None
    assert state.native_deletes == 1
    assert state.capsule_references == 1


def test_a_failed_release_is_not_repeated() -> None:
    """KiCad can have freed the board before it reported the failure."""
    state = runtime()

    class FailingBoard(NativeBoard):
        """Report a failure once the board is gone."""

        @staticmethod
        def __swig_destroy__(this: Any) -> None:
            NativeBoard.__swig_destroy__(this)
            raise RuntimeError("native cleanup failed")

    board = FailingBoard(state)
    own(board)
    with pytest.raises(RuntimeError, match="native cleanup failed"):
        release(board)
    release(board)
    assert state.native_deletes == 1


def test_a_board_that_was_never_owned_is_not_released() -> None:
    """The PCB editor's board is not Python's to free."""
    state = runtime()
    board = NativeBoard(state)
    release(board)
    assert board.deleted is False

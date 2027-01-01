"""Reuse a board snapshot while a fresh read of the board still equals its source.

A reader never takes a board on trust: every read asks the backend for the
board's facts again, and only building a snapshot from them is spared.
"""

from collections.abc import Callable
from typing import Optional

from .board_snapshot import BoardSnapshotError, SnapshotSource, build_snapshot
from .model import BoardSnapshot


class SourceSnapshotChanged(BoardSnapshotError):
    """The source or its owner changed while a read was in progress."""


class SourceSnapshotReader:
    """Keep the last snapshot of one board and the source it was built from."""

    def __init__(self) -> None:
        self._generation = 0
        self._closed = False
        self._source: Optional[SnapshotSource] = None
        self._snapshot: Optional[BoardSnapshot] = None

    def invalidate(self) -> None:
        """Supersede pending reads and let go of the last snapshot."""
        self._generation += 1
        self._source = None
        self._snapshot = None

    def close(self) -> None:
        """Supersede pending reads and refuse later ones."""
        self._closed = True
        self.invalidate()

    def lifetime_guard(self) -> Callable[[], None]:
        """Return a check that raises once another read, or a close, came in between.

        KiCad can run other code while it answers, and that code can release
        the board, so a read asks before it goes back to the board and once it
        is done.
        """
        generation = self._generation

        def check() -> None:
            """Reject a read that goes on after a close or a newer read."""
            if self._closed or self._generation != generation:
                raise SourceSnapshotChanged(
                    "The source snapshot owner changed during reading."
                )

        check()
        return check

    def read(
        self, acquire: Callable[[Callable[[], None]], SnapshotSource]
    ) -> BoardSnapshot:
        """Return the snapshot of what ``acquire`` reads now.

        ``acquire`` is given the read's lifetime guard. A nested read
        supersedes this one, and its snapshot stays.
        """
        if self._closed:
            raise SourceSnapshotChanged("The source snapshot owner is closed.")
        self._generation += 1
        guard = self.lifetime_guard()
        source = acquire(guard)
        guard()
        if self._snapshot is None or source != self._source:
            self._snapshot = build_snapshot(source)
            self._source = source
        return self._snapshot

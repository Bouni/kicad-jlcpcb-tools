"""Let a caller stop a read of its board between two of KiCad's answers."""

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from typing import Any, Optional


def unguarded() -> None:
    """Allow every read, for a caller whose board stays open meanwhile."""


class _Refusal(BaseException):
    """Carry what a guard raised out of the read it stopped.

    It is no Exception, so it passes the handlers that make a failed read a
    part of the answer, or a BackendError.
    """

    def __init__(self, error: Exception) -> None:
        super().__init__(error)
        self.error = error


@contextmanager
def guarded(
    guard: Optional[Callable[[], None]],  # noqa: UP045
) -> Iterator[Callable[[], None]]:
    """Yield what a read calls before each thing it asks KiCad.

    That calls ``guard``, which is called before the block and after it too.
    What ``guard`` raises leaves the block as it was raised, also in place of
    an error in the block: a board that is gone can answer with any.
    """

    asked = guard or unguarded

    def check() -> None:
        try:
            asked()
        except Exception as error:
            raise _Refusal(error) from error

    try:
        check()
        try:
            yield check
        except Exception:
            check()
            raise
        check()
    except _Refusal as refusal:
        refused = refusal.error
    else:
        return
    raise refused


def each(items: Iterable[Any], check: Callable[[], None]) -> Iterator[Any]:
    """Yield ``items``, with a check before each is fetched and before it is read.

    There is one before they are listed too, and one before it turns out that
    there are no more.
    """
    check()
    for item in items:
        check()
        yield item
        check()

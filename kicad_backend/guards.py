"""Let a caller stop a read of its board between two of KiCad's answers."""

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from typing import Any, Optional, Protocol


class Check(Protocol):
    """What a read calls between two things it asks KiCad.

    ``check(item.GetStart())`` hands KiCad's answer on, unless the read has to
    stop by then. An answer can be a part of the item it is about, as a position
    is, so it isn't looked at before that.
    """

    def __call__(self, answer: Any = None) -> Any:
        """Return ``answer``, or raise to stop the read."""


def unguarded(answer: Any = None) -> Any:
    """Allow every read, for a caller whose board stays open meanwhile."""
    return answer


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
) -> Iterator[Check]:
    """Yield what a read calls before each thing it asks KiCad.

    That calls ``guard``, which is called before the block and after it too.
    What ``guard`` raises leaves the block as it was raised, also in place of
    an error in the block: a board that is gone can answer with any.
    """

    asked = guard or unguarded

    def check(answer: Any = None) -> Any:
        try:
            asked()
        except Exception as error:
            raise _Refusal(error) from error
        return answer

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


def each(items: Iterable[Any], check: Check) -> Iterator[Any]:
    """Yield ``items``, with a check before each is fetched and before it is read.

    There is one before they are listed too, and one once there are no more.
    """
    check()
    for item in check(iter(items)):
        yield check(item)
        check()
    check()

"""What the application layer tells the user.

An operation returns its ``Message``s with its result, for the view to show
with the rows that changed. What can't wait for the result goes through the
view's ``Notifier``, which the view implements: a ``Notice`` reports a problem
an operation met, and progress says how far a long one is.
"""

from dataclasses import dataclass
from typing import Optional, Protocol


@dataclass(frozen=True)
class Message:
    """A line for the user's log: ``level`` is "info" or "warning"."""

    level: str
    text: str

    @classmethod
    def info(cls, text: str) -> "Message":
        """Report what an operation did."""
        return cls("info", text)

    @classmethod
    def warning(cls, text: str) -> "Message":
        """Report what an operation left out, and why."""
        return cls("warning", text)


@dataclass(frozen=True)
class Notice:
    """A problem an operation met, with the error behind it.

    ``blocking`` means the project cannot be edited until the problem is
    fixed: the board was closed or replaced, or holds a write that could
    not be undone. Other notices leave editing available.
    """

    text: str
    error: Optional[BaseException] = None  # noqa: UP045
    blocking: bool = False


class Notifier(Protocol):
    """What a view is told without asking for it."""

    def notice(self, notice: Notice) -> None:
        """Show a problem an operation met."""
        ...

    def progress(self, text: str) -> None:
        """Show how far a long operation is."""
        ...

    def footprints_checked(self, references: tuple[str, ...]) -> None:
        """Show the footprint check's verdict on parts it waited for.

        This one is mostly called on the check's own thread, which waits for
        it, so it must only pass the references on to the view's thread.
        """
        ...

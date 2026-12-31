"""The wait for JLC's footprints ends when they are there, or as the user chooses."""

from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import MagicMock

import pytest

from jlcfootprint.controller import Waiting

from .wx_harness import load_siblings, wx_stubs

ID_OK, ID_CANCEL, ID_IGNORE, ID_ABORT = 1, 2, 3, 4
EVT_BUTTON, EVT_TIMER = "button", "timer"
NONE = Waiting((), 0.0)


class _Control:
    """A control that keeps its id, its texts, its values and its handlers."""

    def __init__(self, parent: Any, id: int = 0, *args: Any, **_options: Any) -> None:
        self.id, self.args = id, args
        self.labels: list[str] = []
        self.values: list[int] = []
        self.handlers: dict[str, Callable[[Any], None]] = {}
        parent.controls.append(self)

    def Bind(self, event: str, handler: Callable[[Any], None]) -> None:
        self.handlers[event] = handler

    def SetLabel(self, label: str) -> None:
        self.labels.append(label)

    def SetValue(self, value: int) -> None:
        # A gauge rejects values outside its range.
        assert 0 <= value <= self.args[0]
        self.values.append(value)

    def Wrap(self, _width: int) -> None:
        """Do nothing: the double has no lines."""

    def SetDefault(self) -> None:
        """Do nothing: the double has no Enter key."""


class _Timer:
    """A timer that says whether it runs."""

    def __init__(self, dialog: Any) -> None:
        self.running = False
        dialog.timer = self

    def Start(self, _milliseconds: int) -> None:
        self.running = True

    def Stop(self) -> None:
        self.running = False


class _Dialog:
    """A dialog whose modal loop lets the timer fire, or presses the next button.

    As on Windows, it is modal until ``ShowModal`` returns, and the timer fires once
    more before that. What a handler raises does not reach the caller, as in wx.

    ``presses`` holds what happens in each turn: a button's id, or None for the
    timer, which also fires once the list is used up.
    """

    opened: list["_Dialog"]
    presses: list[Optional[int]]

    def __init__(self, parent: Any, id: int = 0, title: str = "") -> None:
        del id, title
        self.parent = parent
        self.controls: list[_Control] = []
        self.handlers: dict[str, Callable[[Any], None]] = {}
        self.timer: Any = None
        self.modal = self.shown = self.destroyed = False
        self.result = 0
        self.printed: list[Exception] = []
        self.opened.append(self)

    def __enter__(self) -> "_Dialog":
        return self

    def __exit__(self, *_error: object) -> None:
        self.destroyed = True

    def __getattr__(self, name: str) -> Any:
        if name[:1].isupper():  # layout and the like
            return lambda *_args, **_options: None
        raise AttributeError(name)

    def Bind(self, event: str, handler: Callable[[Any], None], _source: Any) -> None:
        self.handlers[event] = handler

    def FromDIP(self, size: Any) -> Any:
        return size

    def IsModal(self) -> bool:
        return self.modal

    def IsShown(self) -> bool:
        return self.shown

    def EndModal(self, result: int) -> None:
        assert self.shown, "ended twice"
        self.shown, self.result = False, result

    def _fire(self, handler: Callable[[Any], None]) -> None:
        try:
            handler(None)
        except Exception as error:
            self.printed.append(error)

    def ShowModal(self) -> int:
        """Run turns until one ends the dialog."""
        self.modal = self.shown = True
        for _turn in range(50):
            pressed = self.presses.pop(0) if self.presses else None
            if pressed is None:
                assert self.timer.running
                self._fire(self.handlers[EVT_TIMER])
            else:
                (button,) = (each for each in self.controls if each.id == pressed)
                # wx itself ends a dialog for Cancel, but for no id of its own.
                press = button.handlers.get(EVT_BUTTON)
                self._fire(press) if press else self.EndModal(pressed)
            if not self.shown:
                self._fire(self.handlers[EVT_TIMER])
                self.modal = False
                assert self.printed == []
                return self.result
        raise AssertionError(f"the wait does not end: {self.printed}")


@pytest.fixture
def ui() -> Iterator[SimpleNamespace]:
    """Load the wait against the doubles."""
    dialog = type("ScriptedDialog", (_Dialog,), {"opened": [], "presses": []})
    kinds = {
        kind: type(kind, (_Control,), {}) for kind in ("StaticText", "Gauge", "Button")
    }
    wx = wx_stubs(
        Dialog=dialog,
        Timer=_Timer,
        Size=lambda width, _height: SimpleNamespace(GetWidth=lambda: width),
        BoxSizer=MagicMock(),
        ID_OK=ID_OK,
        ID_CANCEL=ID_CANCEL,
        ID_IGNORE=ID_IGNORE,
        ID_ABORT=ID_ABORT,
        EVT_BUTTON=EVT_BUTTON,
        EVT_TIMER=EVT_TIMER,
        **kinds,
    )
    with load_siblings("_footprint_wait", ("footprint_wait",), wx) as loaded:
        yield SimpleNamespace(module=loaded["footprint_wait"], dialog=dialog)


def _in_turn(*states: Waiting) -> Callable[[], Waiting]:
    """Return what gives these states one after the other, and then the last."""
    left = list(states)
    return lambda: left.pop(0) if len(left) > 1 else left[0]


def _wait(ui: SimpleNamespace, *states: Waiting) -> str:
    """Wait through these states; return how it ended."""
    return ui.module.wait_for_footprints("window", _in_turn(*states)).name


def test_nothing_to_wait_for_opens_no_dialog(ui: SimpleNamespace) -> None:
    """A board whose footprints are all known generates without a flash."""
    assert _wait(ui, NONE) == "ARRIVED"
    assert ui.dialog.opened == []


def test_the_dialog_counts_the_parts_up_and_closes_by_itself(
    ui: SimpleNamespace,
) -> None:
    """It names what is missing and how long that takes."""
    all_three = Waiting(("Q1", "Q2", "D1"), 8.0)
    result = _wait(ui, all_three, all_three, Waiting(("D1",), 2.0), NONE)
    assert result == "ARRIVED"
    (dialog,) = ui.dialog.opened
    assert dialog.parent == "window"
    assert dialog.gauge.args == (3,)
    assert dialog.gauge.values == [0, 0, 2]
    first, last = dialog.message.labels
    assert "3 part(s): Q1, Q2, D1\n" in first
    assert "About 8 s left\n" in first
    assert "1 part(s): D1\n" in last
    assert dialog.destroyed
    assert not dialog.timer.running


def test_a_long_list_of_parts_is_cut(ui: SimpleNamespace) -> None:
    """The dialog keeps its size on a board with hundreds of new parts."""
    names = tuple(f"R{number}" for number in range(1, 301))
    _wait(ui, Waiting(names, 90.0), NONE)
    message = ui.dialog.opened[0].message.labels[0]
    assert "300 part(s): R1, R2, R3, R4, R5, R6, …\n" in message


@pytest.mark.parametrize(
    ("button", "result"), [(ID_IGNORE, "SKIPPED"), (ID_CANCEL, "CANCELLED")]
)
def test_the_user_ends_the_wait(ui: SimpleNamespace, button: int, result: str) -> None:
    """Skip goes on without the rest; Cancel stops Generate."""
    ui.dialog.presses += [None, None, button]
    assert _wait(ui, Waiting(("Q1",), 2.0)) == result
    assert ui.dialog.opened[0].destroyed


def test_what_arrives_after_the_user_cancelled_changes_nothing(
    ui: SimpleNamespace,
) -> None:
    """The timer fires once more while the dialog closes."""
    ui.dialog.presses.append(ID_CANCEL)
    assert _wait(ui, Waiting(("Q1",), 2.0), NONE) == "CANCELLED"


def test_more_missing_parts_than_at_first_are_no_error(ui: SimpleNamespace) -> None:
    """The count stays at none done when parts join those waited for."""
    states = (Waiting(("Q1",), 2.0), Waiting(("Q1", "Q2"), 4.0), NONE)
    assert _wait(ui, *states) == "ARRIVED"
    assert ui.dialog.opened[0].gauge.values == [0, 0]


def test_the_dialog_goes_when_the_check_fails(ui: SimpleNamespace) -> None:
    """An error ends the wait and reaches the caller; wx would only print it."""
    states = iter([Waiting(("Q1",), 2.0)])

    def waiting() -> Waiting:
        for state in states:
            return state
        raise RuntimeError("the check ended")

    with pytest.raises(RuntimeError, match="the check ended"):
        ui.module.wait_for_footprints(None, waiting)
    assert ui.dialog.opened[0].destroyed

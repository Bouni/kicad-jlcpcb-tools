"""A checkbox click names its rows and leaves the selection as it was.

Each list below handles a click in one platform's order, as measured on
wxGTK and macOS and as read in the wx source for Windows.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
import time
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from .wx_harness import load_siblings, module, wx_stubs

BOM = 6


class _Item:
    def __init__(self, row: Any) -> None:
        self.row = row

    def IsOk(self) -> bool:
        return self.row is not None

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Item) and self.row is other.row

    __hash__ = None


class _List:
    """A multi-selection list whose selection events reach the window."""

    def __init__(self, order: str) -> None:
        self.order = order
        self.rows = [[f"R{index}"] for index in range(6)]
        self.data = self.rows
        self.selected: list[Any] = []
        self.focused: Any = None
        self.down = False
        self.on_selection: Callable[[], None] = lambda: None
        self.handlers: dict[Any, Any] = {}
        self.on_inclusion_click: Any = None
        self.redrawn: list[Any] = []

    def ItemChanged(self, item: _Item) -> None:
        self.redrawn.append(item.row)

    ItemToObject = staticmethod(lambda item: item.row)
    ObjectToItem = staticmethod(_Item)

    def GetMainWindow(self) -> _List:
        return self

    def Bind(self, event: Any, handler: Any) -> None:
        self.handlers[event] = handler

    def GetSelections(self) -> list[_Item]:
        return [_Item(row) for row in self.selected]

    def IsSelected(self, item: _Item) -> bool:
        return any(row is item.row for row in self.selected)

    def GetCurrentItem(self) -> _Item:
        return _Item(self.focused)

    def SetCurrentItem(self, item: _Item) -> None:
        self.focused = item.row

    def UnselectAll(self) -> None:
        self._select([])

    def SetSelections(self, items: list[_Item]) -> None:
        self._select([item.row for item in items])
        if self.order == "windows":
            self.focused = items[-1].row

    def _select(self, rows: list[Any]) -> None:
        self.selected = list(rows)
        self.on_selection()

    def press(self, row: Any, *, extend: bool = False) -> None:
        """Press the button on a row's ticked checkbox."""
        self.down = True
        was_selected = any(row is s for s in self.selected)
        if self.order != "gtk":
            self.handlers["EVT_LEFT_DOWN"](
                SimpleNamespace(
                    Skip=lambda: None,
                    CmdDown=lambda: extend,
                    ShiftDown=lambda: False,
                )
            )
        if self.order == "mac":
            return
        if self.order == "windows":
            self.focused = row
            if extend:
                self._select([*self.selected, row])
            elif not was_selected:
                self._select([row])
            self.collapse = was_selected
        self.on_inclusion_click(row, BOM, False)
        if self.order == "gtk":
            self.focused = row
            self._select([row])

    def release(self, row: Any) -> None:
        """Release it; Windows only now reduces a multi-selection.

        macOS reports the click here, and reduces the selection in ``settle``.
        """
        self.down = False
        if self.order == "mac":
            self.collapse = len(self.selected) > 1 and self.IsSelected(_Item(row))
            if not self.IsSelected(_Item(row)):
                self.selected = [row]
                self.on_inclusion_click(row, BOM, False)
                self.on_selection()
            else:
                self.on_inclusion_click(row, BOM, False)
        if self.order == "windows" and self.collapse:
            self._select([row])

    def right_press(self, row: Any) -> None:
        """Press the right button, which selects an unselected row for the menu.

        GTK handles the button itself, so only its selection change is seen.
        """
        if self.order != "gtk":
            self.handlers["EVT_RIGHT_DOWN"](SimpleNamespace(Skip=lambda: None))
        if not self.IsSelected(_Item(row)):
            self._select([row])

    def settle(self, row: Any) -> None:
        """Let the double-click time pass; macOS then reduces a multi-selection."""
        if self.order == "mac" and self.collapse:
            self.collapse = False
            self._select([row])


class _Loop:
    """Deferred calls: ``after`` runs on the next pass, ``later`` on a timer."""

    def __init__(self) -> None:
        self.after: list[tuple] = []
        self.later: list[tuple] = []

    def turn(self) -> None:
        pending, self.after = self.after, []
        for function, args in pending:
            function(*args)

    def timers(self) -> None:
        self.turn()
        pending, self.later = self.later, []
        for function, args in pending:
            function(*args)


@pytest.fixture(params=["gtk", "windows", "mac"])
def clicks(request: pytest.FixtureRequest) -> Iterator[SimpleNamespace]:
    """Return a list in one platform's order with the real click handling."""
    loop = _Loop()
    control = _List(request.param)
    stubs = wx_stubs()
    wx, dv = stubs["wx"], stubs["wx.dataview"]
    wx.EVT_LEFT_DOWN, wx.EVT_LEFT_DCLICK = "EVT_LEFT_DOWN", "EVT_LEFT_DCLICK"
    wx.EVT_RIGHT_DOWN = "EVT_RIGHT_DOWN"
    wx.CallAfter = lambda function, *args: loop.after.append((function, args))
    wx.CallLater = lambda _ms, function, *args: loop.later.append((function, args))
    wx.SystemSettings = SimpleNamespace(GetMetric=lambda _metric: 500)
    wx.SYS_DCLICK_MSEC = "SYS_DCLICK_MSEC"
    wx.GetMouseState = lambda: SimpleNamespace(LeftIsDown=lambda: control.down)
    dv.DataViewItemArray = list
    with load_siblings(
        "_inclusion_checkbox_tests",
        ["inclusion_checkboxes"],
        {**stubs, "_inclusion_checkbox_tests.datamodel": module("datamodel")},
    ) as modules:
        changes: list[Any] = []
        restored: list[list[str]] = []
        seen: list[list[str]] = []
        handler = modules["inclusion_checkboxes"].InclusionCheckboxes(
            control,
            control,
            lambda rows, column, state: changes.append(
                ([row[0] for row in rows], column, state)
            ),
            lambda: restored.append([row[0] for row in control.selected]),
        )

        def on_selection() -> None:
            if not handler.owns_selection_change():
                seen.append([row[0] for row in control.selected])

        def click(index: int) -> None:
            control.press(control.rows[index])
            loop.turn()
            if control.order == "mac":
                # The held button runs the event loop, timers included.
                loop.timers()
            control.release(control.rows[index])

        def choose(*indexes: int) -> None:
            control.selected = [control.rows[index] for index in indexes]
            control.focused = control.selected[-1] if indexes else None

        control.on_selection = on_selection
        yield SimpleNamespace(
            control=control,
            loop=loop,
            handler=handler,
            changes=changes,
            restored=restored,
            seen=seen,
            click=click,
            choose=choose,
            selected=lambda: [row[0] for row in control.selected],
        )


def test_a_click_on_a_selected_row_changes_them_all(clicks: SimpleNamespace) -> None:
    """All three rows take the clicked state and stay selected."""
    clicks.choose(1, 2, 3)

    clicks.click(2)
    clicks.loop.timers()
    clicks.control.settle(clicks.control.rows[2])
    clicks.loop.timers()

    assert clicks.changes == [(["R1", "R2", "R3"], BOM, False)]
    assert clicks.selected() == ["R1", "R2", "R3"]
    assert clicks.restored[-1] == ["R1", "R2", "R3"]
    assert clicks.seen == []
    assert not clicks.handler.holding


@pytest.mark.parametrize("selection", [(1, 2, 3), ()])
def test_a_click_on_another_row_changes_that_row_alone(
    clicks: SimpleNamespace, selection: tuple[int, ...]
) -> None:
    """The rows that were selected keep their state and their selection."""
    clicks.choose(*selection)

    clicks.click(5)
    clicks.loop.timers()

    assert clicks.changes == [(["R5"], BOM, False)]
    assert clicks.selected() == [f"R{index}" for index in selection]


def test_a_second_click_before_the_selection_is_back_uses_the_users(
    clicks: SimpleNamespace,
) -> None:
    """A double-click changes the same rows twice, not the clicked row the second time."""
    clicks.choose(1, 2, 3)

    clicks.click(2)
    clicks.click(2)
    clicks.loop.timers()

    assert [rows for rows, _column, _state in clicks.changes] == [
        ["R1", "R2", "R3"],
        ["R1", "R2", "R3"],
    ]
    assert clicks.selected() == ["R1", "R2", "R3"]


@pytest.mark.parametrize("clicks", ["mac"], indirect=True)
def test_a_press_on_the_clicked_row_selects_it_alone(clicks: SimpleNamespace) -> None:
    """A press after the click is the user's, even where macOS would reduce too."""
    clicks.choose(1, 2, 3)
    clicks.click(2)
    clicks.loop.timers()

    clicks.control.press(clicks.control.rows[2])
    clicks.control._select([clicks.control.rows[2]])
    clicks.loop.timers()

    assert clicks.selected() == ["R2"]
    assert clicks.seen == [["R2"]]


@pytest.mark.parametrize("clicks", ["mac"], indirect=True)
def test_the_clicked_row_can_be_selected_later(
    clicks: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once macOS has had its time, the row selected alone is the user's choice."""
    clicks.choose(1, 2, 3)
    clicks.click(2)
    clicks.loop.timers()

    later = time.monotonic() + 10
    monkeypatch.setattr(time, "monotonic", lambda: later)
    clicks.control._select([clicks.control.rows[2]])
    clicks.loop.timers()

    assert clicks.selected() == ["R2"]


def test_a_right_click_on_the_clicked_row_selects_it(clicks: SimpleNamespace) -> None:
    """The menu then acts on that row, not on the rows selected before the click."""
    clicks.choose(1, 2)
    clicks.click(5)
    clicks.loop.timers()
    assert clicks.selected() == ["R1", "R2"]

    clicks.control.right_press(clicks.control.rows[5])
    clicks.loop.timers()

    assert clicks.selected() == ["R5"]
    assert clicks.seen[-1] == ["R5"]


@pytest.mark.parametrize("clicks", ["windows", "mac"], indirect=True)
@pytest.mark.parametrize(
    "clicked, right_clicked, selection",
    [(5, 5, ["R5"]), (5, 2, ["R1", "R2"]), (2, 2, ["R1", "R2"])],
)
def test_a_right_click_before_the_selection_is_back_finds_it(
    clicks: SimpleNamespace, clicked: int, right_clicked: int, selection: list[str]
) -> None:
    """A slow edit can hold the timer up; the menu still acts on the rows shown."""
    clicks.choose(1, 2)
    clicks.click(clicked)

    clicks.control.right_press(clicks.control.rows[right_clicked])
    assert clicks.selected() == selection
    clicks.loop.timers()

    assert clicks.selected() == selection


@pytest.mark.parametrize(
    "clicked, right_clicked, selection, chosen",
    [
        (5, 5, ["R5"], True),
        (2, 2, ["R1", "R2"], False),
        (5, None, ["R1", "R2"], False),
    ],
)
def test_the_menu_acts_on_its_row_while_the_selection_is_held(
    clicks: SimpleNamespace,
    clicked: int,
    right_clicked: Optional[int],
    selection: list[str],
    chosen: bool,
) -> None:
    """The timer fires while the menu is open and must not change its rows.

    GTK sends no press, and no selection change for a row the click selected.
    """
    clicks.choose(1, 2)
    clicks.click(clicked)
    row = None if right_clicked is None else clicks.control.rows[right_clicked]

    if row is not None:
        clicks.control.right_press(row)
    held = clicks.handler.holding
    assert clicks.handler.settle_for_menu(_Item(row)) is (chosen and held)
    assert not clicks.handler.holding
    assert clicks.selected() == selection
    clicks.loop.timers()

    assert clicks.selected() == selection


@pytest.mark.parametrize("clicks", ["gtk", "windows"], indirect=True)
def test_the_selection_waits_for_the_button(clicks: SimpleNamespace) -> None:
    """A held button would undo a selection put back before its release."""
    clicks.choose(1, 2, 3)
    row = clicks.control.rows[2]

    clicks.control.press(row)
    clicks.loop.timers()
    assert clicks.handler.holding
    clicks.control.release(row)
    clicks.loop.timers()

    assert clicks.selected() == ["R1", "R2", "R3"]


def test_rows_the_edit_removed_are_not_selected_again(clicks: SimpleNamespace) -> None:
    """A refilled list keeps what is left of the selection."""
    clicks.choose(1, 2, 3)

    clicks.click(2)
    clicks.control.data = [clicks.control.rows[index] for index in (0, 1, 3)]
    clicks.loop.timers()

    assert clicks.selected() == ["R1", "R3"]


def test_a_selection_made_before_the_restore_is_kept(clicks: SimpleNamespace) -> None:
    """The user's next click wins over putting the earlier selection back."""
    clicks.choose(1, 2, 3)

    clicks.click(2)
    clicks.control._select([clicks.control.rows[5]])
    clicks.loop.timers()

    assert clicks.selected() == ["R5"]
    assert clicks.seen == [["R5"]]
    assert clicks.restored == []


def test_a_refilled_list_keeps_the_selection_it_made(clicks: SimpleNamespace) -> None:
    """None of the clicked rows is left, so there is nothing to put back."""
    clicks.choose(1, 2, 3)

    clicks.click(2)
    clicks.control.data = [[f"R{index}"] for index in range(6)]
    clicks.control.selected = [clicks.control.data[1], clicks.control.data[2]]
    clicks.loop.timers()

    assert clicks.selected() == ["R1", "R2"]


def test_the_focus_stays_on_the_clicked_row(clicks: SimpleNamespace) -> None:
    """Arrow keys go on from the row that was clicked, where the list moved there."""
    clicks.choose(1, 2, 3)

    clicks.click(2)
    clicks.loop.timers()

    expected = "R3" if clicks.control.order == "mac" else "R2"
    assert clicks.control.focused == [expected]


@pytest.mark.parametrize("clicks", ["windows"], indirect=True)
def test_a_click_that_extends_the_selection_changes_no_row(
    clicks: SimpleNamespace,
) -> None:
    """Windows reports the checkbox even with Ctrl or Shift held."""
    clicks.choose(1, 2)
    row = clicks.control.rows[4]

    clicks.control.press(row, extend=True)
    clicks.loop.timers()

    assert clicks.changes == []
    assert clicks.selected() == ["R1", "R2", "R4"]
    assert clicks.control.redrawn == [row]

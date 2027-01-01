"""The right-click menu's JLC footprint entries reach the session and log what it says."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from .wx_harness import load, package_stubs, wx_stubs

YES, NO = "yes", "no"


class _Item:
    """A menu entry that keeps its label and whether it can be chosen."""

    def __init__(self, label: str) -> None:
        self.label, self.enabled = label, True

    def Enable(self, enabled: bool) -> None:
        self.enabled = enabled


class _Menu:
    """A menu that runs the handler bound to an entry, unless the entry is disabled."""

    def __init__(self) -> None:
        self.items: list[Optional[_Item]] = []
        self.handlers: dict[str, Callable[[Any], None]] = {}
        self.submenus: dict[str, _Menu] = {}

    def Append(self, _id: int, label: str) -> _Item:
        self.items.append(_Item(label))
        return self.items[-1]

    def AppendSeparator(self) -> None:
        self.items.append(None)

    def AppendSubMenu(self, menu: _Menu, label: str) -> None:
        self.submenus[label] = menu

    def Bind(self, _event: Any, handler: Callable[[Any], None], item: _Item) -> None:
        self.handlers[item.label] = handler

    def choose(self, label: str) -> None:
        (item,) = [item for item in self.items if item and item.label == label]
        assert item.enabled
        self.handlers[label](None)


class _Footprints:
    """The session's side: each action names itself in the line it has for the log."""

    board_estimate = "7 part numbers, about 16 s"
    running = True

    def __init__(self) -> None:
        self.refetched: list[list[str]] = []

    def refetch(self, references: list[str]) -> SimpleNamespace:
        self.refetched.append(references)
        return SimpleNamespace(messages=("refetch",))

    def __getattr__(self, name: str) -> Callable[[], SimpleNamespace]:
        assert name in ("recheck", "refetch_board", "clear_cache")
        return lambda: SimpleNamespace(messages=(name,))


@pytest.fixture
def opened() -> Iterator[Callable[..., SimpleNamespace]]:
    """Open the submenu for a selection; ``answer`` is what the user says to a question."""
    asked: list[tuple[str, str]] = []
    state = SimpleNamespace(answer=YES)

    def ask(text: str, title: str, style: int, parent: Any) -> str:
        assert parent == "window"
        assert style == 1 | 2 | 4, "No is the default of a question"
        asked.append((title, text))
        return state.answer

    stubs = wx_stubs(
        Menu=_Menu,
        MessageBox=ask,
        ID_ANY=-1,
        EVT_MENU="menu",
        YES=YES,
        YES_NO=1,
        NO_DEFAULT=2,
        ICON_QUESTION=4,
    )
    package = "footprint_menu_tests"
    module = load(package, "footprint_menu", {**package_stubs(package), **stubs})

    def open_menu(
        *selected: str, answer: str = YES, running: bool = True
    ) -> SimpleNamespace:
        state.answer = answer
        menu, footprints, logged, shown = _Menu(), _Footprints(), [], []
        footprints.running = running
        module.append_footprint_menu(
            menu, "window", footprints, list(selected), shown.append, logged.extend
        )
        return SimpleNamespace(
            submenu=menu.submenus["JLC footprint"],
            footprints=footprints,
            logged=logged,
            shown=shown,
            asked=asked,
        )

    yield open_menu


def test_the_entries_and_what_a_selection_changes(
    opened: Callable[..., SimpleNamespace],
) -> None:
    """Those about the selected parts need one with a part number, details just one."""
    for selected in ((), ("R1",), ("R1", "R5")):
        items = opened(*selected).submenu.items
        assert [item and (item.label, item.enabled) for item in items] == [
            ("Details…", len(selected) == 1),
            ("Re-fetch data", bool(selected)),
            None,
            ("Re-check board", True),
            ("Refresh board data…", True),
            ("Clear cache…", True),
        ]


def test_the_details_of_a_part_need_a_check_that_runs(
    opened: Callable[..., SimpleNamespace],
) -> None:
    """One that can't run says so in the hover text of its sign."""
    ui = opened("R1")
    ui.submenu.choose("Details…")
    assert ui.shown == ["R1"]
    assert not opened("R1", running=False).submenu.items[0].enabled


def test_the_selected_parts_are_fetched_again_without_a_question(
    opened: Callable[..., SimpleNamespace],
) -> None:
    """All of them in one go; their data costs a few requests."""
    ui = opened("R1", "R5")
    ui.submenu.choose("Re-fetch data")
    assert ui.footprints.refetched == [["R1", "R5"]]
    ui.submenu.choose("Re-check board")
    assert ui.logged == ["refetch", "recheck"]
    assert ui.asked == []


@pytest.mark.parametrize(
    ("label", "action"),
    [("Refresh board data…", "refetch_board"), ("Clear cache…", "clear_cache")],
)
def test_what_fetches_the_whole_board_asks_first(
    opened: Callable[..., SimpleNamespace], label: str, action: str
) -> None:
    """The question says how much is fetched, and that the user's own turns stay."""
    ui = opened(answer=NO)
    ui.submenu.choose(label)
    assert ui.logged == []
    ((title, text),) = ui.asked
    assert title == "JLC footprint"
    assert "7 part numbers, about 16 s" in text
    assert "The rotations you set are kept." in text

    ui = opened(answer=YES)
    ui.submenu.choose(label)
    assert ui.logged == [action]

"""The parts list's own actions: its checkboxes and its right-click menu (#975)."""

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from . import part_preferences_test_support as support
from .part_preferences_test_support import Footprint

mainwindow = support.mainwindow
make_window = support.make_window

REF, BOM, POS, LCSC = 0, 6, 7, 3


def _columns(window: Any, *references: str) -> None:
    """Give the list its columns, and one row for each reference."""
    model = window.partlist_data_model
    model.columns = {"REF_COL": REF, "BOM_COL": BOM, "POS_COL": POS}
    model.data = [[reference] for reference in references]


@pytest.mark.parametrize("column, bits", [(BOM, 0x08), (POS, 0x04)])
def test_a_checkbox_sets_the_rows_on_the_board_and_in_the_list(
    make_window: Callable[..., Any], column: int, bits: int
) -> None:
    """Unticking a mixed pair excludes both; the other flag is not touched."""
    window = make_window(
        footprints=[Footprint("R1", bom=True, pos=True), Footprint("R2")]
    )
    _columns(window, "R1", "R2")

    window._set_inclusion([["R1"], ["R2"]], column, False)

    board = window.pcbnew.GetBoard()
    assert board.footprints["R1"].GetAttributes() == 0x0C
    assert board.footprints["R2"].GetAttributes() == bits
    assert [
        call.args[0] for call in window.partlist_data_model.set_bom_pos.call_args_list
    ] == ["R1", "R2"]
    window.partlist_data_model.ItemChanged.assert_not_called()


def test_a_refused_click_draws_the_boxes_again(
    make_window: Callable[..., Any],
) -> None:
    """While generation runs nothing is written, and the list shows the board."""
    window = make_window(footprints=[Footprint("R1")])
    _columns(window, "R1")
    window.session.generating = True

    window._set_inclusion([["R1"]], BOM, False)

    assert window.pcbnew.GetBoard().footprints["R1"].GetAttributes() == 0
    window.partlist_data_model.set_bom_pos.assert_not_called()
    window.partlist_data_model.ItemChanged.assert_called_once_with("R1")


def test_a_row_left_out_of_the_click_is_drawn_again(
    make_window: Callable[..., Any],
) -> None:
    """R9 is gone from the board; R1 changes and only R9's box is redrawn."""
    window = make_window(footprints=[Footprint("R1")])
    _columns(window, "R1", "R9")

    window._set_inclusion([["R1"], ["R9"]], BOM, False)

    assert window.pcbnew.GetBoard().footprints["R1"].GetAttributes() == 0x08
    window.partlist_data_model.ItemChanged.assert_called_once_with("R9")


def test_a_click_that_empties_the_list_redraws_nothing(
    make_window: Callable[..., Any],
) -> None:
    """A blocking notice empties the list; its old rows are not touched."""
    window = make_window(footprints=[Footprint("R1")])
    _columns(window, "R1")
    model = window.partlist_data_model
    model.RemoveAll.side_effect = model.data.clear
    window.pcbnew.GetBoard().filename = "/elsewhere/other.kicad_pcb"

    window._set_inclusion([["R1"]], BOM, False)

    assert window._project_storage_unavailable is True
    assert model.data == []
    model.ItemChanged.assert_not_called()


@pytest.mark.parametrize("own", [True, False])
def test_the_lists_own_selection_change_is_not_followed(
    make_window: Callable[..., Any], own: bool
) -> None:
    """Auto-select alike and the board see only what the user selects."""
    window = make_window()
    window.select_alike_in_progress = False
    window._inclusion_checkboxes = SimpleNamespace(owns_selection_change=lambda: own)
    window._follow_selection = MagicMock()

    window.OnFootprintSelected()

    assert window._follow_selection.called is not own


@pytest.mark.parametrize("column, opens", [(BOM, False), (POS, False), (LCSC, True)])
def test_double_clicking_a_checkbox_does_not_open_the_part_selector(
    make_window: Callable[..., Any], column: int, opens: bool
) -> None:
    """The event goes on, so the list can take the second click."""
    window = make_window()
    _columns(window)
    window.select_part = MagicMock()
    event = SimpleNamespace(GetColumn=lambda: column, Skip=MagicMock())

    window.OnRowActivated(event)

    assert window.select_part.called is opens
    assert event.Skip.called is not opens


@pytest.mark.parametrize(
    "key, modified, selected, opens, passed_on",
    [
        ("WXK_RETURN", False, 1, True, False),
        ("WXK_NUMPAD_ENTER", False, 2, True, False),
        ("WXK_RETURN", False, 0, False, False),
        ("WXK_RETURN", True, 1, False, True),
        ("WXK_SPACE", False, 1, False, True),
    ],
)
def test_enter_assigns_a_part_whichever_column_was_clicked(
    make_window: Callable[..., Any],
    mainwindow: Any,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    modified: bool,
    selected: int,
    opens: bool,
    passed_on: bool,
) -> None:
    """Enter never reaches the list's checkboxes; other keys do."""
    for name in ("WXK_RETURN", "WXK_NUMPAD_ENTER"):
        monkeypatch.setattr(mainwindow.wx, name, name, raising=False)
    window = make_window()
    window.select_part = MagicMock()
    window.footprint_list.GetSelectedItemsCount.return_value = selected
    event = SimpleNamespace(
        GetKeyCode=lambda: key, HasAnyModifiers=lambda: modified, Skip=MagicMock()
    )

    window.OnListKey(event)

    assert window.select_part.called is opens
    assert event.Skip.called is passed_on


def test_the_right_click_menu_removes_the_selected_numbers(
    make_window: Callable[..., Any], mainwindow: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Remove LCSC number clears the selected rows, as the button does."""
    window = make_window(footprints=[Footprint("R1"), Footprint("R2")])
    window.footprint_list.GetSelections.return_value = ["R2"]
    menu = MagicMock()
    monkeypatch.setattr(mainwindow.wx, "Menu", lambda: menu, raising=False)
    monkeypatch.setattr(
        mainwindow.wx, "MenuItem", lambda _menu, _id, label: label, raising=False
    )

    window._inclusion_checkboxes = MagicMock()
    window._inclusion_checkboxes.settle_for_menu.return_value = False

    window.OnRightDown(MagicMock())

    actions = {call.args[2]: call.args[1] for call in menu.Bind.call_args_list}
    actions["Remove LCSC number"](None)
    board = window.pcbnew.GetBoard()
    assert board.footprints["R1"].field.text == "C100"
    assert board.footprints["R2"].field.text == ""

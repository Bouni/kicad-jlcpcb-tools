"""The real window shows its selected-component count below the list (#933)."""

from typing import Any

import pytest

from .native_window_support import _SelectableFootprint, window_ui
from .native_wx_support import pump, wait_until

__all__ = ["window_ui"]
pytestmark = pytest.mark.native_wx


def _board(ui: Any, ordinary: bool) -> None:
    """Give the board three 10k resistors and one 22k, alike by value."""
    for index, value in ((2, "10k"), (3, "22k"), (4, "10k")):
        part = _SelectableFootprint(ui.board, f"component-{index}", f"R{index}")
        part.fields["Value"] = value
        ui.board.parts.append(part)
    if ordinary:
        ui.board.names = []
        ui.board.current = ""


def _label(ui: Any) -> str:
    label = ui.dialog.selection_count_label
    assert label.IsShown()
    return label.GetLabel()


def test_auto_select_alike_shows_how_many_rows_it_selected(window_ui: Any) -> None:
    """One click on a 10k selects all three, and the label says so."""
    _board(window_ui, ordinary=True)

    def check(ui: Any) -> None:
        dialog = ui.dialog
        control = dialog.footprint_list
        model = dialog.partlist_data_model
        assert _label(ui) == "Selected components: 0"
        dialog.auto_select_alike = True
        (row,) = [data for data in model.get_all() if data[0] == "R1"]
        item = model.ObjectToItem(row)
        control.Select(item)
        event = ui.wx.dataview.DataViewEvent(
            ui.wx.dataview.wxEVT_DATAVIEW_SELECTION_CHANGED, control, item
        )
        control.GetEventHandler().ProcessEvent(event)
        pump(ui.wx)

        assert control.GetSelectedItemsCount() == 3
        assert _label(ui) == "Selected components: 3"

        control.UnselectAll()
        event = ui.wx.dataview.DataViewEvent(
            ui.wx.dataview.wxEVT_DATAVIEW_SELECTION_CHANGED, control, item
        )
        control.GetEventHandler().ProcessEvent(event)
        pump(ui.wx)
        assert _label(ui) == "Selected components: 0"

    window_ui.run(check)


def test_the_variant_matrix_selection_is_counted(window_ui: Any) -> None:
    """The matrix replaces the list in variant mode; its selection is shown."""
    _board(window_ui, ordinary=False)

    def check(ui: Any) -> None:
        view = ui.controller.view
        wanted = tuple(row.component_id for row in view.model.rows[:2])
        view.select_components(wanted, "A")
        wait_until(
            ui.wx,
            lambda: _label(ui) == "Selected components: 2",
            reason="The label did not count the matrix selection",
        )

    window_ui.run(check)

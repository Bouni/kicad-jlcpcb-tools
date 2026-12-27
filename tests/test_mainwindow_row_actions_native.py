"""Real mouse clicks on the parts list's BOM checkboxes (#975)."""

from typing import Any

import pytest

from .native_window_support import _SelectableFootprint, window_ui
from .native_wx_support import pump, wait_until

__all__ = ["window_ui"]
pytestmark = [pytest.mark.native_wx, pytest.mark.os_input]


def _ordinary_board(ui: Any) -> None:
    """Give the board five alike resistors and no design variants."""
    for index in range(2, 6):
        part = _SelectableFootprint(ui.board, f"component-{index}", f"R{index}")
        part.fields["Value"] = "10k"
        ui.board.parts.append(part)
    ui.board.names = []
    ui.board.current = ""


@pytest.mark.parametrize(
    "clicked, changed", [("R2", {"R1", "R2", "R3"}), ("R5", {"R5"})]
)
@pytest.mark.parametrize("double", [False, True])
def test_a_click_changes_its_rows_and_keeps_the_selection(
    window_ui: Any, clicked: str, changed: set[str], double: bool
) -> None:
    """A click on a selected row changes them all; elsewhere, that row alone.

    Auto-select alike is on and every row is alike. A double-click ends where
    it began and opens no part selector.
    """
    _ordinary_board(window_ui)

    def check(ui: Any) -> None:
        wx = ui.wx
        dialog = ui.dialog
        control, model = dialog.footprint_list, dialog.partlist_data_model
        dialog.auto_select_alike = True
        opened, activated = [], []
        dialog.select_part = lambda *_: opened.append(True)
        rows = {row[0]: row for row in model.get_all()}
        bom = model.columns["BOM_COL"]
        before = {reference: row[bom] for reference, row in rows.items()}
        assert set(before.values()) == {True}
        items = wx.dataview.DataViewItemArray()
        for reference in ("R1", "R2", "R3"):
            items.append(model.ObjectToItem(rows[reference]))
        control.SetSelections(items)
        dialog.Raise()
        wait_until(wx, dialog.IsActive)
        (column,) = [c for c in control.GetColumns() if c.GetModelColumn() == bom]
        control.EnsureVisible(model.ObjectToItem(rows[clicked]), column)
        pump(wx)

        def selected() -> set[str]:
            return {model.get_reference(item) for item in control.GetSelections()}

        assert selected() == {"R1", "R2", "R3"}
        box = control.GetItemRect(model.ObjectToItem(rows[clicked]), column)
        simulator = wx.UIActionSimulator()
        point = control.ClientToScreen(
            wx.Point(box.x + box.width // 2, box.y + box.height // 2)
        )
        assert simulator.MouseMove(point)
        toggles = []
        set_inclusion = dialog._inclusion_checkboxes._change

        def on_activated(event: Any) -> None:
            activated.append(event.GetColumn())
            event.Skip()

        control.Bind(wx.dataview.EVT_DATAVIEW_ITEM_ACTIVATED, on_activated)
        dialog._inclusion_checkboxes._change = lambda *change: (
            toggles.append(change),
            set_inclusion(*change),
        )
        for count in range(1, 3 if double else 2):
            # A hand's second click comes after the first has been applied.
            assert simulator.MouseClick()
            wait_until(wx, lambda count=count: len(toggles) == count)
        wait_until(wx, lambda: not dialog._inclusion_checkboxes.holding)

        excluded = {reference for reference, row in rows.items() if not row[bom]}
        assert excluded == (set() if double else changed)
        assert selected() == {"R1", "R2", "R3"}
        assert dialog.selection_count_label.GetLabel() == "Selected components: 3"
        assert activated == ([bom] if double else [])
        assert not opened

    window_ui.run(check)

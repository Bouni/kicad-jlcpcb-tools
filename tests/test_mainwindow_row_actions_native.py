"""Real mouse clicks on the parts list's BOM checkboxes (#975)."""

from typing import Any

import pytest

from .native_window_support import _SelectableFootprint, window_ui
from .native_wx_support import wait_until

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


def _select(ui: Any, *references: str) -> None:
    """Select rows in the front window, as the user has them before a click."""
    wx, dialog = ui.wx, ui.dialog
    model = dialog.partlist_data_model
    items = wx.dataview.DataViewItemArray()
    for row in model.get_all():
        if row[0] in references:
            items.append(model.ObjectToItem(row))
    dialog.footprint_list.SetSelections(items)
    dialog.Raise()
    wait_until(wx, dialog.IsActive)


def _selected(ui: Any) -> set[str]:
    model = ui.dialog.partlist_data_model
    return {
        model.get_reference(item) for item in ui.dialog.footprint_list.GetSelections()
    }


def _aim(ui: Any, reference: str) -> Any:
    """Move the pointer to a row's BOM checkbox once the list is laid out."""
    wx, control = ui.wx, ui.dialog.footprint_list
    model = ui.dialog.partlist_data_model
    bom = model.columns["BOM_COL"]
    (column,) = [c for c in control.GetColumns() if c.GetModelColumn() == bom]
    (row,) = [row for row in model.get_all() if row[0] == reference]
    item = model.ObjectToItem(row)
    control.EnsureVisible(item, column)
    points: list[Any] = [None]

    def settled() -> bool:
        box = control.GetItemRect(item, column)
        points.append(
            control.ClientToScreen(
                wx.Point(box.x + box.width // 2, box.y + box.height // 2)
            )
            if box.width and box.height
            else None
        )
        # Three alike in a row: the list can still move after its first layout.
        return points[-1] is not None and points[-3:] == [points[-1]] * 3

    wait_until(wx, settled)
    simulator = wx.UIActionSimulator()
    assert simulator.MouseMove(points[-1])
    return simulator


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
        _select(ui, "R1", "R2", "R3")
        simulator = _aim(ui, clicked)
        assert _selected(ui) == {"R1", "R2", "R3"}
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
        assert _selected(ui) == {"R1", "R2", "R3"}
        assert dialog.selection_count_label.GetLabel() == "Selected components: 3"
        assert activated == ([bom] if double else [])
        assert not opened

    window_ui.run(check)


@pytest.mark.parametrize(
    "clicked, alike, rows",
    [
        ("R5", False, {"R5"}),
        ("R5", True, {"R1", "R2", "R3", "R4", "R5"}),
        ("R2", True, {"R1", "R2"}),
    ],
)
def test_a_menu_opened_before_the_selection_is_back_keeps_its_rows(
    window_ui: Any,
    monkeypatch: pytest.MonkeyPatch,
    clicked: str,
    alike: bool,
    rows: set[str],
) -> None:
    """The timer that puts the selection back fires while the menu is open.

    Auto-select alike widens a row the user chose, not a selection put back.
    """
    _ordinary_board(window_ui)

    def check(ui: Any) -> None:
        wx, dialog = ui.wx, ui.dialog
        dialog.auto_select_alike = alike
        checkboxes = dialog._inclusion_checkboxes
        restore, fired, seen = checkboxes._restore, [], []
        # Long enough for the right-click to come first on a slow machine.
        monkeypatch.setitem(
            type(checkboxes)._on_click.__globals__, "RESTORE_DELAY_MS", 1000
        )

        def timer() -> None:
            restore()
            fired.append(True)

        checkboxes._restore = timer

        def popup(_menu: Any) -> None:
            fired.clear()
            seen.append(_selected(ui))
            wait_until(wx, lambda: bool(fired))
            seen.append(_selected(ui))

        dialog.footprint_list.PopupMenu = popup
        _select(ui, "R1", "R2")
        simulator = _aim(ui, clicked)
        assert simulator.MouseClick()
        assert simulator.MouseClick(wx.MOUSE_BTN_RIGHT)
        wait_until(wx, lambda: len(seen) == 2)

        assert seen == [rows, rows]
        assert dialog.selection_count_label.GetLabel() == (
            f"Selected components: {len(rows)}"
        )

    window_ui.run(check)


def test_enter_after_a_click_opens_the_part_selector(window_ui: Any) -> None:
    """GTK keeps the clicked column, where Enter would change another row's box."""
    _ordinary_board(window_ui)

    def check(ui: Any) -> None:
        wx, dialog = ui.wx, ui.dialog
        dialog.auto_select_alike = False
        opened: list[set[str]] = []
        dialog.select_part = lambda *_: opened.append(_selected(ui))
        model = dialog.partlist_data_model
        bom = model.columns["BOM_COL"]

        def excluded() -> set[str]:
            return {row[0] for row in model.get_all() if not row[bom]}

        _select(ui, "R2")
        simulator = _aim(ui, "R2")
        assert simulator.MouseClick()
        wait_until(wx, lambda: excluded() == {"R2"})
        wait_until(wx, lambda: not dialog._inclusion_checkboxes.holding)

        assert simulator.Char(wx.WXK_DOWN)
        wait_until(wx, lambda: _selected(ui) not in ({"R2"}, set()))
        moved = _selected(ui)
        assert simulator.Char(wx.WXK_RETURN)
        wait_until(wx, lambda: bool(opened) or excluded() != {"R2"})

        assert opened == [moved]
        assert excluded() == {"R2"}

    window_ui.run(check)

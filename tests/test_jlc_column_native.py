"""The parts list's JLC column in the real window, with a stand-in for the check."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jlcfootprint import presentation as signs

from .jlcfootprint_detail_support import look_closer
from .jlcfootprint_fetch_support import sot23
from .jlcfootprint_support import recorded
from .native_window_support import _SelectableFootprint, window_ui
from .native_wx_support import pump, wait_until

__all__ = ["window_ui"]
pytestmark = pytest.mark.native_wx

SHOWN = {
    "R1": signs.GOOD,
    "R2": signs.WRONG._replace(help="Does not fit."),
    "R3": signs.BLANK,
    "R4": signs.WAITING,
}


def _four_parts(ui: Any) -> None:
    """Give the board four parts and no design variants."""
    for index in range(2, 5):
        ui.board.parts.append(
            _SelectableFootprint(ui.board, f"component-{index}", f"R{index}")
        )
    ui.board.names = []
    ui.board.current = ""


def _turn_on(dialog: Any) -> SimpleNamespace:
    """Show the check's signs in the list; ``on`` says whether the setting is on."""
    check = SimpleNamespace(on=True, asked=[])
    footprints = dialog.session.footprints
    footprints.refresh = lambda _board: check.on
    footprints.text = lambda _reference: "180°"
    footprints.sign = lambda part, _rules: (
        SHOWN[part["reference"]] if check.on else signs.BLANK
    )
    dialog.populate_footprint_list()
    return check


def _in_drawn_order(control: Any, model: Any) -> list[str]:
    """Return the references from the top row down."""
    rows = sorted(
        model.data, key=lambda row: control.GetItemRect(model.ObjectToItem(row)).y
    )
    return [row[0] for row in rows]


def test_the_column_comes_and_goes_with_the_check(window_ui: Any) -> None:
    """It is hidden until the check is on, and as narrow as Std beside it."""
    _four_parts(window_ui)

    def check(ui: Any) -> None:
        dialog, control = ui.dialog, ui.dialog.footprint_list
        jlc = dialog.jlc_column
        (std,) = [each for each in control.GetColumns() if each.GetTitle() == "Std"]
        assert jlc.IsHidden()
        state = _turn_on(dialog)
        assert not jlc.IsHidden()
        # GTK gives a column its width when it next lays the list out.
        wait_until(ui.wx, lambda: jlc.GetWidth() == std.GetWidth())
        assert control.GetColumnPosition(jlc) + 1 == control.GetColumnPosition(std)
        state.on = False
        dialog.populate_footprint_list()
        pump(ui.wx)
        assert jlc.IsHidden()

    window_ui.run(check)


def test_sorting_brings_the_parts_that_need_a_look_to_the_top(window_ui: Any) -> None:
    """Each sign has its colour, and one that changes is drawn in place."""
    _four_parts(window_ui)

    def check(ui: Any) -> None:
        dialog = ui.dialog
        control, model = dialog.footprint_list, dialog.partlist_data_model
        column = model.columns["JLC_COL"]
        _turn_on(dialog)
        dialog.jlc_column.SetSortOrder(True)
        model.Resort()
        pump(ui.wx)
        assert _in_drawn_order(control, model) == ["R2", "R4", "R1", "R3"]
        (part,) = dialog.session.board.by_reference("R4")
        model.set_correction(part.key, "180°", signs.OVERRIDE)
        pump(ui.wx)

        glyphs, colours = [], []
        for row in model.data:
            attr = ui.wx.dataview.DataViewItemAttr()
            styled = model.GetAttr(model.ObjectToItem(row), column, attr)
            glyphs.append(model.GetValue(model.ObjectToItem(row), column))
            colours.append(attr.GetColour().Get() if styled else None)
        assert glyphs == ["✓", "✗", "", "✓"]
        assert colours[2] is None
        assert len(set(colours)) == 4

    window_ui.run(check)


@pytest.mark.parametrize("clicked", ["jlc_column", "correction_column"])
def test_a_double_click_on_a_sign_or_a_rotation_opens_the_details(
    window_ui: Any, tmp_path: Path, clicked: str
) -> None:
    """The dialog follows the check while it is open, and goes when it is closed."""
    _four_parts(window_ui)

    def check(ui: Any) -> None:
        wx, dialog = ui.wx, ui.dialog
        control, model = dialog.footprint_list, dialog.partlist_data_model
        _turn_on(dialog)
        footprints = dialog.session.footprints
        footprints.check = SimpleNamespace(stop=lambda: None)
        item = model.ObjectToItem(model.data[1])
        assert model.get_reference(item) == "R2"
        turns = {model.get_key(item): [None, 90]}
        footprints.detail = lambda key, _corrections: look_closer(
            tmp_path, sot23("R2"), recorded("C2132"), turn=turns[key].pop(0)
        )
        seen = []

        def while_open() -> None:
            details = dialog._footprint_details
            try:
                seen.append((details.GetTitle(), details.summary.GetLabel()[:13]))
                dialog._show_checked_footprints(list(turns))
                seen.append(details.summary.GetLabel()[:12].rstrip())
            finally:
                details.EndModal(wx.ID_CANCEL)

        wx.CallAfter(while_open)
        control.ProcessEvent(
            wx.dataview.DataViewEvent(
                wx.dataview.wxEVT_DATAVIEW_ITEM_ACTIVATED,
                control,
                getattr(dialog, clicked),
                item,
            )
        )
        assert seen == [("R2 · C2132", "✓ Turned 180°"), "✓ Turned 90°"]
        assert dialog._footprint_details is None
        assert len(dialog.settings["jlcfootprint"]["details_size"]) == 2

    window_ui.run(check)

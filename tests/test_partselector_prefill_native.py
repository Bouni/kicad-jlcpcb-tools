"""The note naming field searches that found nothing sits beside the result count."""

import importlib
from typing import Any

import pytest

from .native_window_support import window_ui
from .native_wx_support import pump, wait_until

__all__ = ["window_ui"]
pytestmark = pytest.mark.native_wx


def test_the_note_sits_beside_the_count_and_the_list_stays_put(
    window_ui: Any,
) -> None:
    """The amber note stays whole on the result row as the count widens, then goes."""
    window_ui.board.names = []
    window_ui.board.current = ""

    def check(ui: Any) -> None:
        prefill = importlib.import_module(
            ui.selector_module.__package__ + ".search_prefill"
        )
        one_row = ui.catalog._search({})
        found = {"LM358 SOIC-8": one_row, "10kΩ 0603": one_row}
        ui.catalog.search.side_effect = lambda parameters: found.get(
            parameters["keyword"], []
        )
        missing = (prefill.FieldPrefill("MPN", "LM358DR-R&D"),)
        selector = ui.selector_module.PartSelectorDialog(
            ui.dialog, {"U1": "LM358 SOIC-8"}, prefill=missing
        )
        ui.dialog._part_selector = selector
        selector.Show()
        pump(ui.wx)
        note, count = selector.prefill_note, selector.result_count
        assert selector.keyword.GetValue() == "LM358 SOIC-8"
        assert note.IsShown()
        assert note.GetLabelText() == 'No part is named by MPN "LM358DR-R&D".'
        background = ui.wx.SystemSettings.GetColour(ui.wx.SYS_COLOUR_WINDOW)
        dark = background.GetLuminance() < 0.5
        amber = (255, 211, 102) if dark else (128, 52, 0)
        assert note.GetForegroundColour().Get(False) == amber
        list_at = selector.part_list.GetScreenPosition()
        # Opening again on 1000 rows, the search limit, widens the count text
        # while the note's label stays the same.
        for rows in (one_row, one_row * 1000):
            found["LM358 SOIC-8"] = rows
            selector.update_for({"U1": "LM358 SOIC-8"}, prefill=missing)
            pump(ui.wx)
            assert note.IsShown()
            shown, row = note.GetRect(), count.GetRect()
            assert shown.x >= row.GetRight(), count.GetLabel()
            assert shown.y < row.GetBottom() and row.y < shown.GetBottom()
            assert shown.GetRight() <= selector.GetClientSize().width
            assert shown.width >= note.GetBestSize().width
            assert selector.part_list.GetScreenPosition() == list_at
        selector.search()
        pump(ui.wx)
        assert not note.IsShown()
        assert selector.part_list.GetScreenPosition() == list_at
        selector.update_for({"R1": "10kΩ 0603"})
        pump(ui.wx)
        assert not note.IsShown()
        assert selector.keyword.GetValue() == "10kΩ 0603"
        assert selector.part_list.GetScreenPosition() == list_at
        selector.Close()
        wait_until(ui.wx, lambda: not selector)

    window_ui.run(check)


def test_only_an_edit_in_the_box_ends_the_wait_for_a_catalog(
    window_ui: Any,
) -> None:
    """The selector's own text in the box is no edit; typing back to it is one."""
    window_ui.board.names = []
    window_ui.board.current = ""

    def check(ui: Any) -> None:
        prefill = importlib.import_module(
            ui.selector_module.__package__ + ".search_prefill"
        )
        row = {"LCSC Part": "C7950", "MFR.Part": "LM358DR", "Stock": "10000"}
        named = [tuple(row.get(field, "") for field in ui.selector_module.DB_FIELDS)]
        ui.catalog.search.side_effect = lambda parameters: (
            named if parameters["keyword"] == "LM358DR" else []
        )
        own, mpn = "LM358 SOIC-8", (prefill.FieldPrefill("MPN", "LM358DR"),)
        selector = ui.selector_module.PartSelectorDialog(
            ui.dialog, {"U1": own}, prefill=mpn
        )
        ui.dialog._part_selector = selector
        selector.Show()
        pump(ui.wx)
        assert selector.keyword.GetValue() == "LM358DR"

        # Opening again without a catalog puts the parts' own text in the box,
        # which reports no edit, so the field searches run when one arrives.
        ui.dialog._catalog_ready = False
        selector.update_for({"U1": own}, prefill=mpn)
        pump(ui.wx)
        assert selector.keyword.GetValue() == own
        ui.dialog._catalog_ready = True
        selector.refresh_catalog()
        assert selector.keyword.GetValue() == "LM358DR"

        # Typed over and put back, as Undo does: the box stays the user's.
        ui.dialog._catalog_ready = False
        selector.update_for({"U1": own}, prefill=mpn)
        selector.keyword.SetValue("NE5532")
        selector.keyword.SetValue(own)
        pump(ui.wx)
        selector.search_timer.Stop()
        ui.dialog._catalog_ready = True
        selector.refresh_catalog()
        assert selector.keyword.GetValue() == own
        selector.Close()
        wait_until(ui.wx, lambda: not selector)

    window_ui.run(check)

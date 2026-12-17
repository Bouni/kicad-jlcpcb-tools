"""Select part in the real main window opens the selector on a shared MPN."""

from typing import Any

import pytest

from .native_window_support import _SelectableFootprint, window_ui
from .native_wx_support import pump, wait_until

__all__ = ["window_ui"]
pytestmark = pytest.mark.native_wx

MPN = "RC0603FR-0710KL"


@pytest.mark.parametrize("stocked", [True, False], ids=["found", "not-found"])
def test_select_part_opens_on_the_mpn_both_parts_share(
    window_ui: Any, stocked: bool
) -> None:
    """Two resistors with one MPN open on it, or on their value with a note."""
    window_ui.board.names = []
    window_ui.board.current = ""
    window_ui.board.parts.append(
        _SelectableFootprint(window_ui.board, "component-2", "R2")
    )
    for part in window_ui.board.parts:
        part.fields["MPN"] = MPN

    def check(ui: Any) -> None:
        rows = ui.catalog._search({})
        fields = ui.selector_module.DB_FIELDS
        named = [
            tuple(
                MPN if field == "MFR.Part" else value
                for field, value in zip(fields, row)
            )
            for row in rows
        ]
        ui.catalog.search.side_effect = lambda parameters: (
            (named if stocked else []) if parameters["keyword"] == MPN else rows
        )
        ui.catalog.search.reset_mock()
        ui.dialog.footprint_list.SelectAll()

        ui.dialog.select_part()
        pump(ui.wx)

        selector = ui.dialog._part_selector
        searched = [
            call.args[0]["keyword"] for call in ui.catalog.search.call_args_list
        ]
        assert selector.parts == {"R1": "10kΩ", "R2": "10kΩ"}
        if stocked:
            assert searched == [MPN]
            assert selector.keyword.GetValue() == MPN
            assert not selector.prefill_note.IsShown()
        else:
            assert searched == [MPN, "10kΩ"]
            assert selector.keyword.GetValue() == "10kΩ"
            assert selector.prefill_note.IsShown()
            assert (
                selector.prefill_note.GetLabelText()
                == f'No part is named by MPN "{MPN}".'
            )
        assert not ui.messages
        selector.Close()
        wait_until(ui.wx, lambda: not selector)

    window_ui.run(check)

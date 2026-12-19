"""Board quantity in the native BOM estimator (#959)."""

from typing import Any

import pytest

from .native_window_support import window_ui
from .native_wx_support import wait_until

__all__ = ["window_ui"]
pytestmark = pytest.mark.native_wx


def test_two_board_estimate_survives_reopening(window_ui: Any) -> None:
    """The default is five, but an assembly of two can be saved and priced."""
    window_ui.board.names = []
    window_ui.board.current = ""

    def save(ui: Any) -> None:
        control = ui.dialog.bom_estimator_boards_input
        assert control.GetValue() == 5
        assert (control.GetMin(), control.GetMax()) == (2, 10000)
        assert control.GetIncrement() == 1
        control.SetValue(2)
        event = ui.wx.CommandEvent(ui.wx.EVT_TEXT.typeId, control.GetId())
        event.SetEventObject(control)
        control.GetEventHandler().ProcessEvent(event)
        wait_until(ui.wx, lambda: ui.dialog.bom_estimator_board_count == 2)
        assert "BOM Estimate (2 boards)" in ui.dialog.bom_estimator_summary.GetLabel()

    def reopen(ui: Any) -> None:
        assert ui.dialog.bom_estimator_boards_input.GetValue() == 2
        assert ui.dialog.bom_estimator_board_count == 2

    window_ui.run(save, reopen)

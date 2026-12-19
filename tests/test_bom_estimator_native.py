"""Board quantity in the native BOM estimator (#959)."""

import json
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
        assert control.GetIncrement() == 5
        control.SetValue(2)
        event = ui.wx.CommandEvent(ui.wx.EVT_TEXT.typeId, control.GetId())
        event.SetEventObject(control)
        control.GetEventHandler().ProcessEvent(event)
        wait_until(ui.wx, lambda: ui.dialog.bom_estimator_board_count == 2)
        assert control.GetIncrement() == 3
        assert "BOM Estimate (2 boards)" in ui.dialog.bom_estimator_summary.GetLabel()

    def reopen(ui: Any) -> None:
        control = ui.dialog.bom_estimator_boards_input
        assert control.GetValue() == 2
        assert control.GetIncrement() == 3
        assert ui.dialog.bom_estimator_board_count == 2

    window_ui.run(save, reopen)


def test_saved_quantity_rounds_up_before_variant_estimation(window_ui: Any) -> None:
    """The initial control, variant decision and saved setting must agree."""
    window_ui.settings_path.write_text(
        json.dumps({"general": {"bom_estimator_boards": 7}})
    )

    def check(ui: Any) -> None:
        control = ui.dialog.bom_estimator_boards_input
        assert control.GetValue() == 10
        assert control.GetIncrement() == 5
        assert ui.dialog.bom_estimator_decision.board_count == 10
        assert ui.controller.model.board_count == 10

    window_ui.run(check)
    saved = json.loads(window_ui.settings_path.read_text())
    assert saved["general"]["bom_estimator_boards"] == 10


@pytest.mark.os_input
def test_estimator_arrows_and_multidigit_typing(window_ui: Any) -> None:
    """Real keys can leave five in either direction and enter 15 without snapping 1."""
    window_ui.board.names = []
    window_ui.board.current = ""

    def check(ui: Any) -> None:
        wx = ui.wx
        control = ui.dialog.bom_estimator_boards_input
        ui.dialog.Raise()
        control.SetFocus()
        wait_until(wx, ui.dialog.IsActive)
        simulator = wx.UIActionSimulator()

        def press(key: int) -> None:
            assert simulator.KeyDown(key)
            assert simulator.KeyUp(key)

        def expect(count: int) -> None:
            wait_until(wx, lambda: ui.dialog.bom_estimator_board_count == count)
            assert control.GetTextValue() == str(count)
            assert control.GetIncrement() == (3 if count == 2 else 5)

        for key, count in (
            (wx.WXK_DOWN, 2),
            (wx.WXK_UP, 5),
            (wx.WXK_UP, 10),
            (wx.WXK_DOWN, 5),
        ):
            press(key)
            expect(count)
        control.SetSelection(-1, -1)
        press(ord("1"))
        press(ord("5"))
        expect(15)
        control.SetSelection(-1, -1)
        press(ord("7"))
        expect(10)

    window_ui.run(check)

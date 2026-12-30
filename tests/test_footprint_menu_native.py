"""The right-click menu's JLC footprint entries in the real window."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from .native_window_support import window_ui

__all__ = ["window_ui"]
pytestmark = pytest.mark.native_wx


@pytest.mark.parametrize("enabled", [True, False])
def test_the_submenu_acts_on_the_selected_part(window_ui: Any, enabled: bool) -> None:
    """Choosing an entry reaches the session; without the check there is none."""
    window_ui.board.names = []
    window_ui.board.current = ""

    def check(ui: Any) -> None:
        wx, dialog = ui.wx, ui.dialog
        footprints = dialog.session.footprints
        dialog.settings["jlcfootprint"] = {"enabled": enabled}
        done: list[Any] = []
        outcome = SimpleNamespace(messages=())
        footprints.refetch = lambda keys: done.append(keys) or outcome
        footprints.recheck = lambda: done.append("board") or outcome
        labels: list[str] = []

        def popup(menu: Any) -> None:
            for item in menu.GetMenuItems():
                if item.GetSubMenu() is None:
                    continue
                labels.append(item.GetItemLabelText())
                submenu = item.GetSubMenu()
                details, *entries = list(submenu.GetMenuItems())
                # Nothing is fetched here, so no check runs that has any.
                assert details.GetItemLabelText() == "Details…"
                assert not details.IsEnabled()
                for entry in entries[:3]:
                    if not entry.IsSeparator():
                        assert entry.IsEnabled()
                        event = wx.CommandEvent(wx.wxEVT_MENU, entry.GetId())
                        assert submenu.ProcessEvent(event)

        dialog.footprint_list.PopupMenu = popup
        dialog.footprint_list.SelectAll()
        dialog.OnRightDown(wx.dataview.DataViewEvent())
        assert labels == (["JLC footprint"] if enabled else [])
        (part,) = dialog.session.board.components
        assert done == ([[part.key], "board"] if enabled else [])

    window_ui.run(check)

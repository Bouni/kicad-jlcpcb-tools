"""The JLC footprint submenu of the parts list's right-click menu."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from typing import TYPE_CHECKING, Any

# pyright: reportMissingImports=false, reportMissingModuleSource=false
import wx  # pylint: disable=import-error

if TYPE_CHECKING:
    from .app.assignments import Outcome
    from .app.footprints import Footprints
    from .app.notify import Message

TITLE = "JLC footprint"


def append_footprint_menu(
    menu: Any,
    parent: Any,
    footprints: Footprints,
    selected: Sequence[str],
    show_details: Callable[[str], None],
    log: Callable[[Iterable[Message]], None],
) -> None:
    """Append the actions of the footprint check to a right-click menu.

    ``selected`` holds the keys of the selected parts that have an LCSC number,
    and ``show_details`` opens the details of one. ``parent`` is the window the
    questions open over, and ``log`` takes what an action has to say.
    """
    submenu = wx.Menu()

    def add(
        label: str,
        action: Callable[[], Outcome],
        *,
        question: str = "",
        enabled: bool = True,
    ) -> None:
        def run(_event: Any) -> None:
            if not question or _agreed(parent, question, footprints.board_estimate):
                log(action().messages)

        item = submenu.Append(wx.ID_ANY, label)
        item.Enable(enabled)
        submenu.Bind(wx.EVT_MENU, run, item)

    details = submenu.Append(wx.ID_ANY, "Details…")
    details.Enable(len(selected) == 1 and footprints.running)
    submenu.Bind(wx.EVT_MENU, lambda _event: show_details(selected[0]), details)
    add("Re-fetch data", lambda: footprints.refetch(selected), enabled=bool(selected))
    submenu.AppendSeparator()
    add("Re-check board", footprints.recheck)
    add(
        "Refresh board data…",
        footprints.refetch_board,
        question="Fetch JLC's footprint of every part on this board from EasyEDA "
        "again?",
    )
    add(
        "Clear cache…",
        footprints.clear_cache,
        question="Delete the JLC footprints kept for all your projects? This board's "
        "are then fetched again.",
    )
    menu.AppendSubMenu(submenu, TITLE)


def _agreed(parent: Any, question: str, estimate: str) -> bool:
    """Ask before a whole board is fetched, and say how much that is."""
    text = f"{question}\n\nTo fetch: {estimate}. The rotations you set are kept."
    style = wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION
    return wx.MessageBox(text, TITLE, style, parent) == wx.YES

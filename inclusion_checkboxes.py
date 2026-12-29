"""The parts list's BOM and POS checkboxes: which rows a click changes."""

from __future__ import annotations

from collections.abc import Callable
import time
from typing import TYPE_CHECKING, Any, Optional

import wx
import wx.dataview as dv

if TYPE_CHECKING:
    from .datamodel import PartListDataModel

# Windows reduces a multi-selection to the clicked row when the button is
# released, so the selection is put back after that.
RESTORE_DELAY_MS = 50
# macOS does that only once the click can no longer become a double-click,
# measured from the release. This much longer covers a busy event loop.
COLLAPSE_MARGIN_MS = 500


class InclusionCheckboxes:
    """Turn a click on a checkbox into rows and a state, keeping the selection.

    A click on a selected row changes every selected row, and one on any
    other row changes that row alone. Each platform's list also treats the
    click as a selection click, at a different moment, so the selection the
    user had is remembered here and put back. The window asks
    ``owns_selection_change`` about each change that arrives meanwhile. A
    selection the user makes before then is kept instead.

    A click with Ctrl, Cmd or Shift extends the selection and changes no row,
    as in the variant matrix.

    ``change`` gets the rows, the model column and the new state after the
    list has finished with the click. ``restored`` is called once the
    selection is back.
    """

    def __init__(
        self,
        control: dv.DataViewCtrl,
        model: PartListDataModel,
        change: Callable[[list[list[Any]], int, bool], None],
        restored: Callable[[], None],
    ) -> None:
        self.control = control
        self.model = model
        self._change = change
        self._restored = restored
        self._pressed: Optional[list[list[Any]]] = None
        self._extending = False
        self._kept: Optional[list[list[Any]]] = None
        self._clicked: Optional[list[Any]] = None
        self._restoring = False
        self._collapsible: Optional[list[list[Any]]] = None
        self._collapse_deadline = 0.0
        body = control.GetMainWindow() or control
        body.Bind(wx.EVT_LEFT_DOWN, self._on_press)
        body.Bind(wx.EVT_LEFT_DCLICK, self._on_press)
        body.Bind(wx.EVT_RIGHT_DOWN, self._on_right_press)
        model.on_inclusion_click = self._on_click

    @property
    def holding(self) -> bool:
        """Return whether a click's selection is still to be put back."""
        return self._kept is not None

    def owns_selection_change(self) -> bool:
        """Return whether a selection change comes from a checkbox click.

        The list selects just the clicked row. Any other selection is the
        user's next one, so the earlier one is no longer put back.
        """
        if self._restoring:
            return True
        if self._kept is None and self._collapsible is None:
            return False
        selected = self._selected()
        if len(selected) == 1 and selected[0] is self._clicked:
            if self._kept is not None:
                return True
            if time.monotonic() < self._collapse_deadline:
                self._kept, self._collapsible = self._collapsible, None
                wx.CallAfter(self._restore)
                return True
        self._kept = self._collapsible = None
        return False

    def settle_for_menu(self, item: dv.DataViewItem) -> bool:
        """Settle a held selection on the rows a menu opened on ``item`` acts on.

        An open menu runs the event loop, so the timer would change the rows
        under it. GTK reports neither the right press nor, for the row the
        checkbox click selected, a selection change.

        Return whether the item's row, outside the held selection, is now the
        user's selection.
        """
        if self._kept is None:
            return False
        row = self.model.ItemToObject(item) if item.IsOk() else None
        if row is None or any(kept is row for kept in self._kept):
            self._put_back()
            return False
        self._kept = self._collapsible = None
        return True

    def _selected(self) -> list[list[Any]]:
        return [self.model.ItemToObject(i) for i in self.control.GetSelections()]

    def _on_press(self, event: wx.MouseEvent) -> None:
        """Remember the selection where the list changes it before the checkbox."""
        self._pressed = self._selected() if self._kept is None else self._kept
        self._extending = event.CmdDown() or event.ShiftDown()
        self._collapsible = None
        wx.CallLater(RESTORE_DELAY_MS, self._forget_press)
        event.Skip()

    def _on_right_press(self, event: wx.MouseEvent) -> None:
        """Put the selection back before the list selects the row for its menu."""
        self._restore()
        event.Skip()

    def _forget_press(self, released: bool = False) -> None:
        """Forget the press once its click, which macOS reports on release, is over."""
        up = not wx.GetMouseState().LeftIsDown()
        if not (up and released):
            # Look once more after the release, whose event can still be queued.
            wx.CallLater(RESTORE_DELAY_MS, self._forget_press, up)
            return
        self._pressed = None
        self._extending = False

    def _on_click(self, row: list[Any], column: int, included: bool) -> None:
        if self._extending:
            # The list may already draw the box in its new state.
            wx.CallAfter(self.model.ItemChanged, self.model.ObjectToItem(row))
            return
        self._clicked = row
        if self._kept is None:
            self._kept = self._selected() if self._pressed is None else self._pressed
            wx.CallLater(RESTORE_DELAY_MS, self._restore)
        inside = any(kept is row for kept in self._kept)
        rows = self._kept if inside else [row]
        # Only a click inside the selection is followed by a late reduction to
        # its row. After any other, that row selected alone is the user's choice.
        self._collapsible = self._kept if inside else None
        # The list is still handling the click; an edit can show a dialog or
        # refill the list.
        wx.CallAfter(self._deliver, list(rows), column, included)

    def _deliver(self, rows: list[list[Any]], column: int, included: bool) -> None:
        if self.control:
            self._change(rows, column, included)

    def _restore(self) -> None:
        """Select the rows that were selected before the click."""
        if not self.control or self._kept is None:
            return
        if wx.GetMouseState().LeftIsDown():
            wx.CallLater(RESTORE_DELAY_MS, self._restore)
            return
        self._put_back()

    def _put_back(self) -> None:
        kept = self._kept
        shown = [row for row in self.model.data if any(row is k for k in kept)]
        selected = self._selected()
        self._restoring = True
        try:
            # A list refilled since the click has new rows, and the refill
            # looked after its selection.
            if (shown or not kept) and (
                len(shown) != len(selected)
                or any(all(row is not s for s in selected) for row in shown)
            ):
                self._select(shown)
        finally:
            self._restoring = False
            self._kept = None
        self._collapse_deadline = time.monotonic() + (
            (wx.SystemSettings.GetMetric(wx.SYS_DCLICK_MSEC) + COLLAPSE_MARGIN_MS)
            / 1000
        )
        self._restored()

    def _select(self, rows: list[list[Any]]) -> None:
        # Selecting moves the focus on some platforms, and focusing a row
        # scrolls to it on others, so it goes back only when it moved.
        focused = self.control.GetCurrentItem()
        items = dv.DataViewItemArray()
        for row in rows:
            items.append(self.model.ObjectToItem(row))
        self.control.UnselectAll()
        if not rows:
            return
        self.control.SetSelections(items)
        current = self.control.GetCurrentItem()
        if focused.IsOk() and current != focused and self.control.IsSelected(focused):
            self.control.SetCurrentItem(focused)

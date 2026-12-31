"""Wait for JLC's footprints before generating, while the user can skip or cancel."""

from __future__ import annotations

from collections.abc import Callable
import enum
from typing import Any, Optional

# pyright: reportMissingImports=false, reportMissingModuleSource=false
import wx  # pylint: disable=import-error

from .helpers import HighResWxSize
from .jlcfootprint.controller import Waiting
from .jlcfootprint.worker import describe_seconds

POLL_MS = 100


class WaitResult(enum.Enum):
    """How a wait ended."""

    ARRIVED = enum.auto()
    SKIPPED = enum.auto()
    CANCELLED = enum.auto()


def _message(waiting: Waiting) -> str:
    """Say which parts are waited for, how long it takes, and what skipping means."""
    names = waiting.references
    listed = ", ".join(names[:6]) + (", …" if len(names) > 6 else "")
    return (
        f"Waiting for JLC's footprints of {len(names)} part(s): {listed}\n"
        f"About {describe_seconds(waiting.seconds)} left\n\n"
        "Skip generates without them. Your correction rules then place these parts."
    )


class FootprintWaitDialog(wx.Dialog):
    """Show how far the footprints are, and end by itself once none is missing.

    ``wait`` runs it. It is not a ``wx.ProgressDialog``, because that one can't
    tell reliably whether Skip was pressed: ``Update`` returns it in a value
    that wxPython doesn't set beforehand, and on KiCad's macOS build it is True
    with nothing pressed.
    """

    def __init__(
        self, parent: Any, waiting: Callable[[], Waiting], left: Waiting
    ) -> None:
        wx.Dialog.__init__(self, parent, id=wx.ID_ANY, title="JLC footprints")
        self._waiting = waiting
        self._total = len(left.references)
        self._error: Optional[Exception] = None
        self._text = ""
        self._width = HighResWxSize(self, wx.Size(460, -1)).GetWidth()

        self.message = wx.StaticText(self, wx.ID_ANY, "")
        self.gauge = wx.Gauge(self, wx.ID_ANY, self._total)
        self.skip_button = wx.Button(self, wx.ID_IGNORE, "Skip")
        self.cancel_button = wx.Button(self, wx.ID_CANCEL)
        self.cancel_button.SetDefault()
        self.SetEscapeId(wx.ID_CANCEL)
        buttons = wx.BoxSizer(wx.HORIZONTAL)
        buttons.AddStretchSpacer()
        buttons.Add(self.skip_button, 0, wx.RIGHT, 10)
        buttons.Add(self.cancel_button)

        layout = wx.BoxSizer(wx.VERTICAL)
        layout.Add(self.message, 1, wx.ALL | wx.EXPAND, 10)
        layout.Add(self.gauge, 0, wx.LEFT | wx.RIGHT | wx.EXPAND, 10)
        layout.Add(buttons, 0, wx.ALL | wx.EXPAND, 10)
        layout.SetMinSize(wx.Size(self._width, -1))
        self.SetSizer(layout)
        self._show(left)
        self.CentreOnParent()

        self._timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._poll, self._timer)
        self.skip_button.Bind(wx.EVT_BUTTON, lambda _event: self.EndModal(wx.ID_IGNORE))

    def wait(self) -> WaitResult:
        """Show the dialog until the wait is over, and return how it ended.

        An error from asking what is missing ends the wait and is raised here.
        """
        self._timer.Start(POLL_MS)
        try:
            ended = self.ShowModal()
        finally:
            self._timer.Stop()
        if self._error is not None:
            raise self._error
        if ended == wx.ID_OK:
            return WaitResult.ARRIVED
        return WaitResult.SKIPPED if ended == wx.ID_IGNORE else WaitResult.CANCELLED

    def _poll(self, _event: Any) -> None:
        """Ask what is missing now."""
        if not (self.IsModal() and self.IsShown()):
            # The timer can still fire while the dialog closes, and must not
            # replace the user's answer. On Windows it is modal until then.
            return
        try:
            left = self._waiting()
        except Exception as error:
            # Raised out of an event handler it would only be printed, and the
            # wait would never end.
            self._error = error
            self.EndModal(wx.ID_ABORT)
            return
        if left.references:
            self._show(left)
        else:
            self.EndModal(wx.ID_OK)

    def _show(self, left: Waiting) -> None:
        """Show what is missing; the dialog grows for a longer text but never shrinks."""
        # A part whose LCSC number changes meanwhile can add to those missing.
        self.gauge.SetValue(max(0, self._total - len(left.references)))
        text = _message(left)
        if text == self._text:
            return
        self._text = text
        self.message.SetLabel(text)
        self.message.Wrap(self._width)
        self.Fit()
        self.SetMinSize(self.GetSize())


def wait_for_footprints(parent: Any, waiting: Callable[[], Waiting]) -> WaitResult:
    """Show how far the footprints are until none is missing or the user has had enough.

    ``waiting`` is asked again and again for what is missing.
    """
    left = waiting()
    if not left.references:
        return WaitResult.ARRIVED
    with FootprintWaitDialog(parent, waiting, left) as dialog:
        return dialog.wait()

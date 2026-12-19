"""Contains the Action Plugin."""

from functools import partial
import os

import pcbnew  # pylint: disable=import-error
import wx

from .kicad_backend import Unsupported
from .kicad_backend.swig.commit import ActionDispatcher
from .kicad_backend.swig.dialects import select


class JLCPCBPlugin(pcbnew.ActionPlugin):
    """JLCPCBPlugin instance of ActionPlugin."""

    def defaults(self) -> None:
        """Define defaults."""
        # pylint: disable=attribute-defined-outside-init
        self.name = "JLCPCB Tools"
        self.category = "Fabrication data generation"
        self.description = (
            "Generate JLCPCB-compatible Gerber, Excellon, BOM and CPL files"
        )
        self.show_toolbar_button = True
        path, _ = os.path.split(os.path.abspath(__file__))
        self.icon_file_name = os.path.join(path, "jlcpcb-icon.png")
        self._actions = ActionDispatcher(pcbnew, self.name)

    def Run(self) -> None:
        """Open the modeless window or execute one native menu-dispatched edit."""
        try:
            select(pcbnew)
        except Unsupported as error:
            wx.MessageBox(
                str(error), "Unsupported KiCad version", wx.OK | wx.ICON_ERROR
            )
            return

        if self._actions.run_pending():
            return

        from .mainwindow import JLCPCBTools  # noqa: PLC0415

        try:
            frames = []
            dialogs = []
            for frame in wx.GetTopLevelWindows():
                if not frame or frame.IsBeingDeleted():
                    continue
                actions = getattr(frame, "_jlcpcb_actions", None)
                if actions is not None:
                    # KiCad can re-register the action while a window is open.
                    # Its queued edit must check the original board before launch.
                    if actions is not self._actions and actions.run_pending():
                        return
                    if not frame._closing:
                        dialogs.append(frame)
                elif (
                    hasattr(frame, "GetMenuBar")
                    and self._actions.menu_id(frame) is not None
                ):
                    frames.append(frame)
            if len(frames) != 1:
                raise RuntimeError(
                    "Unable to identify the PCB editor's JLCPCB Tools command"
                )
            context = (frames[0], self._actions.board_id())
            for window in dialogs:
                if window._jlcpcb_context != context:
                    continue
                if not window.IsShown():
                    window.Show()
                if window.IsIconized():
                    window.Iconize(False)
                window.Raise()
                window.SetFocus()
                return

            with self._actions.opening():
                dialog = JLCPCBTools(
                    None, commit=partial(self._actions.run, context=context)
                )
                dialog.Center()
                dialog.Show()
                dialog._jlcpcb_context = context
                dialog._jlcpcb_actions = self._actions
        except Exception as exc:
            wx.MessageBox(str(exc), "JLCPCB Tools", wx.OK | wx.ICON_ERROR)

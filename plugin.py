"""Contains the Action Plugin."""

from functools import partial
import os
import sys

import pcbnew  # pylint: disable=import-error
import wx

from .core.plugin_version import plugin_version
from .kicad_backend import Unsupported
from .kicad_backend.swig.commit import ActionDispatcher
from .kicad_backend.swig.dialects import select

# Read when KiCad loads the plugin, which it does again after a PCM update.
VERSION = plugin_version()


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

        # After a PCM update in a running KiCad, the files, the plugin and its
        # window can be from different versions. A PCB editor started on its
        # own doesn't reload the plugin, and KiCad's reload keeps a window
        # module already imported. Importing the window now would bind new code
        # to the old plugin's modules, so check first.
        installed = plugin_version()
        window = sys.modules.get(f"{__package__}.mainwindow")
        if installed != VERSION or (
            window is not None and getattr(window, "LOADED_VERSION", None) != VERSION
        ):
            wx.MessageBox(
                f"JLCPCB Tools {installed} was installed while KiCad was running. "
                "Restart KiCad to use it.",
                "JLCPCB Tools",
                wx.OK | wx.ICON_INFORMATION,
            )
            return

        from .mainwindow import JLCPCBTools  # noqa: PLC0415

        try:
            frames = [
                frame
                for frame in wx.GetTopLevelWindows()
                if frame
                and not frame.IsBeingDeleted()
                and hasattr(frame, "GetMenuBar")
                and self._actions.menu_id(frame) is not None
            ]
            if len(frames) != 1:
                raise RuntimeError(
                    "Unable to identify the PCB editor's JLCPCB Tools command"
                )
            context = (frames[0], self._actions.board_id())
            with self._actions.opening():
                dialog = JLCPCBTools(
                    None, commit=partial(self._actions.run, context=context)
                )
                dialog.Center()
                dialog.Show()
        except Exception as exc:
            wx.MessageBox(str(exc), "JLCPCB Tools", wx.OK | wx.ICON_ERROR)

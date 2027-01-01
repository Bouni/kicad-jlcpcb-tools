"""Entry point for running the plugin in standalone mode, without KiCad."""

from pathlib import Path
from tempfile import TemporaryDirectory

import wx

from .kicad_backend.fake import FakeBackend, board_info, component
from .mainwindow import JLCPCBTools


def demo_backend(folder: Path) -> FakeBackend:
    """Return a board of one part, held in memory and saved as an empty file.

    The window opens only a saved board, and keeps the project's data in the
    board's folder.
    """
    path = folder / "demo.kicad_pcb"
    path.touch()
    resistor = component("R1", value="100", footprint="Resistor_SMD:R_0603_1608Metric")
    return FakeBackend([resistor], info=board_info(str(path)))


if __name__ == "__main__":
    print("starting jlcpcbtools standalone mode...")  # noqa: T201

    # See README.md for how to use this

    app = wx.App(None)

    with TemporaryDirectory() as folder:
        dialog = JLCPCBTools(None, demo_backend(Path(folder)))
        dialog.Center()
        dialog.Show()

        app.MainLoop()

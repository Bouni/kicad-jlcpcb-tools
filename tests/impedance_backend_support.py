"""A board backend for impedance tests whose window has a pcbnew double."""

from types import SimpleNamespace
from typing import Any

from kicad_backend.fake import FakeBackend, board_info
from kicad_backend.records import BoardInfo, Capabilities
from kicad_backend.swig.dialects import select
from kicad_backend.swig.read import board_identity


class WindowBackend(FakeBackend):
    """Identify whatever board the window's pcbnew double has open.

    A test that closes the double's board or opens another one in it then sees
    the backend report the same, by the identity the SWIG backend computes.
    """

    def __init__(self, pcbnew: Any, version: str = "10.0") -> None:
        super().__init__()
        self._pcbnew = pcbnew
        self.set_kicad(version)

    def set_kicad(self, version: str) -> None:
        """Stand for KiCad ``version``, with what its dialect says it can do."""
        dialect = select(SimpleNamespace(GetMajorMinorVersion=lambda: version))
        self.capabilities = Capabilities(version, layer_plots=dialect.layer_plots)

    def info(self) -> BoardInfo:
        """Describe the open board; raise BoardChanged when there is none."""
        board = self._pcbnew.GetBoard()
        token = board_identity(board)
        return board_info(str(board.GetFileName()), token=token)

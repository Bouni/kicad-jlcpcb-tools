"""Plot single layers of a copy of the board into SVG, for images of the board.

Only KiCad 10 can: the copy's settings and items are written as it writes them.
"""

from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Optional

from .. import BackendError
from .copper import box_bounds, copper_layers, edge_bounds


def _colors(pcbnew: Any, theme: str) -> Any:
    """Return a color theme's settings, as KiCad finds and falls back for it."""
    # PCB_PLOT_PARAMS.ColorSettings() gives colors even where none were loaded.
    colors = pcbnew.GetSettingsManager().GetColorSettings(theme)
    if colors is None:
        raise BackendError(f"KiCad could not load the color theme {theme}")
    return colors


def _check_transform(controller: Any) -> None:
    """Refuse a plot KiCad moved or mirrored, which would show another place."""
    plotter = controller.GetPlotter()
    if plotter is None:
        raise BackendError("KiCad did not start its SVG plotter")
    offset = plotter.GetPlotOffsetUserUnits()
    if int(offset.x) or int(offset.y):
        raise BackendError("KiCad plotted the layer from an unexpected origin")
    if plotter.GetPlotMirrored():
        raise BackendError("KiCad mirrored the plot of the layer")


def _plot(board: Any, pcbnew: Any, theme: str, layer: int, directory: str) -> Path:
    """Plot one layer into a file of its own, and return where it is."""
    controller = pcbnew.PLOT_CONTROLLER(board)
    try:
        options = controller.GetPlotOptions()
        options.SetOutputDirectory(directory)
        options.SetFormat(pcbnew.PLOT_FORMAT_SVG)
        options.SetUseAuxOrigin(False)
        options.SetScale(1.0)
        options.SetScaleSelection(1)
        options.SetAutoScale(False)
        options.SetMirror(False)
        options.SetNegative(False)
        options.SetPlotFrameRef(False)
        options.SetPlotValue(True)
        options.SetPlotReference(True)
        options.SetPlotFPText(True)
        options.SetBlackAndWhite(False)
        options.SetTextMode(pcbnew.PLOT_TEXT_MODE_STROKE)
        options.SetSvgFitPageToBoard(False)
        options.SetA4Output(False)
        options.SetFineScaleAdjustX(1.0)
        options.SetFineScaleAdjustY(1.0)
        options.SetWidthAdjust(0)
        options.SetColorSettings(_colors(pcbnew, theme))
        controller.SetLayer(layer)
        if not controller.OpenPlotfile("layer", pcbnew.PLOT_FORMAT_SVG, "Layer"):
            raise BackendError("KiCad could not open the plot of a layer")
        _check_transform(controller)
        if not controller.PlotLayer():
            raise BackendError("KiCad could not plot the layer")
        return Path(directory, str(controller.GetPlotFileName()))
    finally:
        controller.ClosePlot()


class SwigLayerPlotter:
    """Plot the layers of a copy of the board.

    ``check`` is called before each plot, and raises once the copy may not be
    plotted any more. ``release`` lets go of the copy, where it is the plotter's.
    """

    def __init__(
        self,
        board: Any,
        pcbnew: Any,
        theme: str,
        check: Callable[[], object],
        release: Callable[[], None] = lambda: None,
    ) -> None:
        self._board: Optional[Any] = board
        self._pcbnew = pcbnew
        self._theme = theme
        self._check = check
        self._release = release
        self.copper_layers = tuple(copper_layers(board, pcbnew))
        # Read now, because the copy can be gone by the time somebody asks.
        self.edges_nm = edge_bounds(board)
        self.extent_nm = box_bounds(board.ComputeBoundingBox())

    def plot(self, layer: str) -> str:
        """Plot one layer by itself, in the theme's colors, with its text as strokes."""
        board = self._board
        if board is None:
            raise RuntimeError("The layer plotter is closed.")
        number = getattr(self._pcbnew, layer.replace(".", "_"), None)
        if not isinstance(number, int):
            raise BackendError(f"KiCad has no layer named {layer}")
        self._check()
        try:
            with TemporaryDirectory(prefix="jlcpcb-layer-plot-") as directory:
                plotted = _plot(board, self._pcbnew, self._theme, number, directory)
                return plotted.read_text(encoding="utf-8")
        except OSError as error:
            raise BackendError(
                f"Could not write the plot of a layer: {error}"
            ) from error

    def close(self) -> None:
        """Let go of the copy; closing again does nothing."""
        if self._board is not None:
            self._board = None
            self._release()

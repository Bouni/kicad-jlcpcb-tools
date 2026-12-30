"""Write a board's fabrication files through KiCad's plotter and drill writer.

``board`` is the open board or a copy made to show a design variant; both are
plotted alike.
"""

import logging
from pathlib import Path
from typing import Any

from .. import BackendError
from ..records import GerberJob
from .board_items import collection_items, container_items

_LOGGER = logging.getLogger(__name__)


def _placeholder_kind(drawing: Any, pcbnew: Any) -> str:
    """Recognize JLCPCB's text, barcode and serial number markings."""
    if isinstance(drawing, pcbnew.PCB_TEXT):
        return "order number" if drawing.GetText().strip() == "JLCJLCJLCJLC" else ""
    if not isinstance(drawing, pcbnew.PCB_SHAPE) or drawing.GetShape() != pcbnew.S_RECT:
        return ""
    if not (
        (hasattr(drawing, "IsFilled") and drawing.IsFilled())
        or (hasattr(drawing, "IsSolidFill") and drawing.IsSolidFill())
    ):
        return ""
    corners = container_items(drawing.GetRectCorners())
    if not corners:
        return ""
    xs = [point.x for point in corners]
    ys = [point.y for point in corners]
    width = pcbnew.ToMM(max(xs) - min(xs))
    height = pcbnew.ToMM(max(ys) - min(ys))
    if width == height and width in (5, 8, 10):
        return f"2D barcode ({width:g}mm x {height:g}mm)"
    if (width, height) in ((10, 2), (2, 10)):
        return "serial number"
    return ""


def count_placeholders(board: Any, pcbnew: Any) -> int:
    """Count and locate order placeholders on the two silkscreen layers."""
    count = 0
    for drawing in collection_items(board, "GetDrawings"):
        if not (drawing.IsOnLayer(pcbnew.F_SilkS) or drawing.IsOnLayer(pcbnew.B_SilkS)):
            continue
        if kind := _placeholder_kind(drawing, pcbnew):
            centre = drawing.GetCenter()
            _LOGGER.info(
                "Found placeholder for %s at %.1f/%.1f.",
                kind,
                pcbnew.ToMM(centre.x),
                pcbnew.ToMM(centre.y),
            )
            count += 1
    return count


def export_gerbers(board: Any, pcbnew: Any, directory: str, job: GerberJob) -> None:
    """Plot the job's layers in order, one file each."""
    controller = pcbnew.PLOT_CONTROLLER(board)
    try:
        options = controller.GetPlotOptions()
        options.SetOutputDirectory(directory)
        options.SetPlotValue(job.plot_values)
        options.SetPlotReference(job.plot_references)
        options.SetSubtractMaskFromSilk(job.subtract_mask_from_silk)
        options.SetSketchPadsOnFabLayers(False)
        options.SetUseGerberProtelExtensions(False)
        options.SetCreateGerberJobFile(False)
        options.SetUseAuxOrigin(True)
        options.SetUseGerberX2format(True)
        options.SetIncludeGerberNetlistInfo(True)
        options.SetDisableGerberMacros(False)
        options.SetDrillMarksType(pcbnew.DRILL_MARKS_NO_DRILL_SHAPE)
        options.SetPlotFrameRef(False)
        # KiCad's numbers for its layers, those the board does not have included.
        numbers = {
            str(board.GetStandardLayerName(layer)): layer
            for layer in range(pcbnew.PCB_LAYER_ID_COUNT)
        }
        for plotted in job.layers:
            if plotted.layer not in numbers:
                raise BackendError(f"KiCad has no layer named {plotted.layer}")
        for plotted in job.layers:
            layer = numbers[plotted.layer]
            options.SetSkipPlotNPTH_Pads(pcbnew.IsCopperLayer(layer))
            controller.SetLayer(layer)
            opened = controller.OpenPlotfile(
                plotted.suffix, pcbnew.PLOT_FORMAT_GERBER, plotted.description
            )
            if opened is False:
                raise BackendError(
                    f"Could not open plot file for {plotted.description}"
                )
            if controller.PlotLayer() is False:
                raise BackendError(f"Error plotting {plotted.description}")
            _LOGGER.info("Successfully plotted %s", plotted.description)
    finally:
        controller.ClosePlot()


def export_drill(board: Any, pcbnew: Any, directory: str) -> None:
    """Write the drill files and their maps."""
    writer = pcbnew.EXCELLON_WRITER(board)
    mirror = minimal_header = merge_npth = False
    writer.SetOptions(
        mirror, minimal_header, board.GetDesignSettings().GetAuxOrigin(), merge_npth
    )
    metric = drill = drill_map = True
    writer.SetFormat(metric)
    written = writer.CreateDrillandMapFilesSet(directory, drill, drill_map)
    # KiCad answers True though it could not write a drill file, and then writes
    # none after it. The one for unplated holes is always the last.
    if written is False or not any(
        path.is_file() for path in Path(directory).glob("*-NPTH.drl")
    ):
        raise BackendError("Could not generate complete drill and map files")

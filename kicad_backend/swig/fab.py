"""Write a board's fabrication files through KiCad's plotter and drill writer.

``board`` is the open board or a copy made to show a design variant; both are
plotted alike.
"""

import logging
from pathlib import Path
from typing import Any

from .. import BackendError
from ..records import GerberJob

_LOGGER = logging.getLogger(__name__)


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

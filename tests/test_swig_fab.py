"""The SWIG backend's plotter and drill writer calls, over stand-ins for KiCad's."""

from collections.abc import Callable
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, call

import pytest

from kicad_backend import BackendError, GerberJob, GerberLayer
from kicad_backend.swig.fab import export_drill, export_gerbers

# KiCad 9 renumbered its layers.
_NUMBERS = {
    "kicad-8": {"F.Cu": 0, "In1.Cu": 1, "B.Cu": 31, "F.Mask": 39, "Edge.Cuts": 44},
    "kicad-9": {"F.Cu": 0, "F.Mask": 1, "B.Cu": 2, "In1.Cu": 4, "Edge.Cuts": 25},
}
_LAYERS = (
    GerberLayer("F.Cu", "CuTop", "Top layer"),
    GerberLayer("F.Mask", "MaskTop", "Mask top"),
    GerberLayer("In1.Cu", "CuIn1", "Inner layer 1"),
    GerberLayer("Edge.Cuts", "EdgeCuts", "Edges"),
)
_JOB = GerberJob(
    _LAYERS, plot_values=True, plot_references=False, subtract_mask_from_silk=True
)


@pytest.fixture(params=_NUMBERS)
def native(request: pytest.FixtureRequest) -> SimpleNamespace:
    """Provide a KiCad of one layer numbering and the plotter it hands out."""
    numbers = _NUMBERS[request.param]
    names = {number: name for name, number in numbers.items()}
    controller = MagicMock(name="PLOT_CONTROLLER")
    pcbnew = SimpleNamespace(
        PLOT_CONTROLLER=MagicMock(return_value=controller),
        EXCELLON_WRITER=MagicMock(),
        PLOT_FORMAT_GERBER="gerber",
        DRILL_MARKS_NO_DRILL_SHAPE="no marks",
        PCB_LAYER_ID_COUNT=60,
        IsCopperLayer=lambda layer: names[layer].endswith(".Cu"),
    )
    board = MagicMock(name="board")
    board.GetStandardLayerName.side_effect = lambda layer: names.get(
        layer, f"Other.{layer}"
    )
    return SimpleNamespace(
        pcbnew=pcbnew,
        board=board,
        controller=controller,
        options=controller.GetPlotOptions.return_value,
        numbers=numbers,
        writer=pcbnew.EXCELLON_WRITER.return_value,
    )


def test_gerbers_are_plotted_with_the_options_jlcpcb_needs(
    native: SimpleNamespace,
) -> None:
    """The job's three choices, and those that are the same for every board."""
    export_gerbers(native.board, native.pcbnew, "/plots", _JOB)

    native.pcbnew.PLOT_CONTROLLER.assert_called_once_with(native.board)
    options = [
        made for made in native.options.mock_calls if made[0] != "SetSkipPlotNPTH_Pads"
    ]
    assert sorted(options) == sorted(
        [
            call.SetOutputDirectory("/plots"),
            call.SetPlotValue(True),
            call.SetPlotReference(False),
            call.SetSubtractMaskFromSilk(True),
            call.SetSketchPadsOnFabLayers(False),
            call.SetUseGerberProtelExtensions(False),
            call.SetCreateGerberJobFile(False),
            call.SetUseAuxOrigin(True),
            call.SetUseGerberX2format(True),
            call.SetIncludeGerberNetlistInfo(True),
            call.SetDisableGerberMacros(False),
            call.SetDrillMarksType("no marks"),
            call.SetPlotFrameRef(False),
        ]
    )


def test_each_layer_is_plotted_by_its_number_in_the_jobs_order(
    native: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """Copper alone leaves out unplated holes' pads, set before its file opens."""
    caplog.set_level(logging.INFO)

    export_gerbers(native.board, native.pcbnew, "/plots", _JOB)

    steps = [
        made
        for made in native.controller.mock_calls
        if made[0]
        in (
            "GetPlotOptions().SetSkipPlotNPTH_Pads",
            "SetLayer",
            "OpenPlotfile",
            "PlotLayer",
            "ClosePlot",
        )
    ]
    expected = []
    for layer in _LAYERS:
        expected += [
            call.GetPlotOptions().SetSkipPlotNPTH_Pads(layer.layer.endswith(".Cu")),
            call.SetLayer(native.numbers[layer.layer]),
            call.OpenPlotfile(layer.suffix, "gerber", layer.description),
            call.PlotLayer(),
        ]
    assert steps == [*expected, call.ClosePlot()]
    assert [record.getMessage() for record in caplog.records] == [
        f"Successfully plotted {layer.description}" for layer in _LAYERS
    ]


def _fail_to_open(controller: Any) -> None:
    controller.OpenPlotfile.return_value = False


def _fail_to_plot(controller: Any) -> None:
    controller.PlotLayer.return_value = False


def _raise_while_plotting(controller: Any) -> None:
    controller.PlotLayer.side_effect = OSError("plot output denied")


def _raise_for_options(controller: Any) -> None:
    controller.GetPlotOptions.side_effect = OSError("options unavailable")


@pytest.mark.parametrize(
    "fail,error,message",
    [
        (_fail_to_open, BackendError, "Could not open plot file for Top layer"),
        (_fail_to_plot, BackendError, "Error plotting Top layer"),
        (_raise_while_plotting, OSError, "plot output denied"),
        (_raise_for_options, OSError, "options unavailable"),
    ],
)
def test_a_failed_plot_is_raised_and_the_plotter_closed(
    native: SimpleNamespace,
    fail: Callable[[Any], None],
    error: type[Exception],
    message: str,
) -> None:
    """The first layer that fails stops the job, whatever the failure."""
    fail(native.controller)

    with pytest.raises(error, match=message):
        export_gerbers(native.board, native.pcbnew, "/plots", _JOB)

    assert native.controller.OpenPlotfile.call_count <= 1
    native.controller.ClosePlot.assert_called_once_with()


def test_drill_files_are_metric_with_unplated_holes_apart(
    native: SimpleNamespace, tmp_path: Path
) -> None:
    """They are measured from the drill origin, and each gets a map."""
    (tmp_path / "board-NPTH.drl").touch()

    export_drill(native.board, native.pcbnew, str(tmp_path))

    native.pcbnew.EXCELLON_WRITER.assert_called_once_with(native.board)
    origin = native.board.GetDesignSettings().GetAuxOrigin()
    mirror = minimal_header = merge_npth = False
    metric = drill = drill_map = True
    assert native.writer.mock_calls == [
        call.SetOptions(mirror, minimal_header, origin, merge_npth),
        call.SetFormat(metric),
        call.CreateDrillandMapFilesSet(str(tmp_path), drill, drill_map),
    ]


@pytest.mark.parametrize("missing", ["map", "drill file"])
def test_an_incomplete_drill_set_is_raised(
    native: SimpleNamespace, tmp_path: Path, missing: str
) -> None:
    """KiCad answers False for a map it could not write, but True for a drill file."""
    native.writer.CreateDrillandMapFilesSet.return_value = missing != "map"
    if missing == "map":
        (tmp_path / "board-NPTH.drl").touch()

    with pytest.raises(BackendError, match="complete drill and map files"):
        export_drill(native.board, native.pcbnew, str(tmp_path))

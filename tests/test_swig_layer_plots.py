"""Plotting a copy of the open board, against stand-ins for KiCad's own calls."""

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from kicad_backend import BackendError, BoardChanged
from kicad_backend.swig import SwigBackend, layer_plots
from kicad_backend.swig.zones import zones_filled

from .swig_copy_doubles import COLLECTIONS, Board, Item, kicad, zone

_TRACKS = [Item(f'(segment (net "{net}"))') for net in ("USB_P", "GND", "CLK")]


@pytest.fixture
def native() -> SimpleNamespace:
    """Return a pcbnew module whose editor has a board with an item of each kind."""
    source = Board(
        GetFootprints=[Item('(footprint "R")', Zones=())],
        GetTracks=_TRACKS,
        GetDrawings=[Item('(gr_text "${REVISION}")')],
        Zones=[zone()],
    )
    return kicad(source)


def _released(native: SimpleNamespace) -> list[int]:
    """Return how often each board KiCad read was released."""
    return [board.this.released for board in native.parsed]


def test_the_copy_is_the_board_as_the_editor_shows_it(native: SimpleNamespace) -> None:
    """Its tracks stay in the board's own order, which decides what covers what."""
    source = native.GetBoard()
    source.nets["MAINS_L"].net_class = "HV"
    before = deepcopy({**vars(source), "this": None, "items": None})
    plotter = SwigBackend(native).layer_plotter("dark")
    plotter.plot("F.Cu")
    copy = native.plots[0].board
    for name in ("settings", "layers", "layer_names", "layer_types", "filename"):
        assert getattr(copy, name) == getattr(source, name)
    assert copy.items == source.items
    assert copy.nets == source.nets
    assert copy.project is source.project
    assert (copy.variant, copy.variants) == ("Pro", {"Pro": "Everything"})
    assert copy.joined
    assert {**vars(source), "this": None, "items": None} == before
    assert plotter.copper_layers == ("F.Cu", "In1.Cu", "B.Cu")
    assert plotter.edges_nm == (0, 0, 40, 30)
    assert plotter.extent_nm == (-5, -5, 60, 50)
    plotter.close()
    plotter.close()
    assert plotter.extent_nm == (-5, -5, 60, 50)
    assert _released(native) == [1, 1]
    assert source.this.released == 0


def test_a_board_on_its_default_variant_names_none(native: SimpleNamespace) -> None:
    """KiCad's writer has no such variant to describe."""
    native.GetBoard().variant = ""
    SwigBackend(native).layer_plotter("dark").plot("F.Cu")
    copy = native.plots[0].board
    assert (copy.variant, copy.variants) == ("", {})


@pytest.mark.parametrize("name", COLLECTIONS)
def test_a_copy_that_lost_an_item_is_not_plotted(
    native: SimpleNamespace, name: str
) -> None:
    """An image without it could be approved."""
    native.drops.append(native.GetBoard().items[name][0].serialized)
    with pytest.raises(BackendError, match="lacks some of its items"):
        SwigBackend(native).layer_plotter("dark")
    assert _released(native) == [1, 1]


@pytest.mark.parametrize("fault", ["connectivity", "layers"])
def test_a_copy_that_cannot_be_plotted_is_released(
    native: SimpleNamespace, fault: str
) -> None:
    """No plotter is there to release it later."""
    if fault == "connectivity":
        native.connected = False
    else:
        native.LayerName = lambda _layer: "F.Cu"
    with pytest.raises(BackendError):
        SwigBackend(native).layer_plotter("dark")
    assert _released(native) == [1, 1]


def test_a_full_disk_is_reported_as_any_plot_that_fails(
    native: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A review expects that kind of error, and no other, from a plot."""
    plotter = SwigBackend(native).layer_plotter("dark")
    full = MagicMock(side_effect=OSError("No space left on device"))
    monkeypatch.setattr(layer_plots, "TemporaryDirectory", full)
    with pytest.raises(BackendError, match="No space left on device"):
        plotter.plot("F.Cu")


def test_a_board_replaced_while_it_is_copied_is_not_plotted(
    native: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy has that board's project on loan, which KiCad frees with it."""
    lend = Board.SetProject

    def replacing(copy: Board, project: Any, reference_only: bool) -> None:
        lend(copy, project, reference_only)
        native.GetBoard = Board

    monkeypatch.setattr(Board, "SetProject", replacing)
    with pytest.raises(BoardChanged):
        SwigBackend(native).layer_plotter("dark")
    assert _released(native) == [1, 1]


def test_a_layer_is_plotted_with_the_same_options_each_time(
    native: SimpleNamespace,
) -> None:
    """The board's saved plot settings change no image, which is in its own place."""
    plotter = SwigBackend(native).layer_plotter("dark")
    assert plotter.plot("F.Cu") == "<svg>0 in dark colors</svg>"
    native.themes["dark"] = "edited colors"
    assert plotter.plot("F.SilkS") == "<svg>5 in edited colors</svg>"
    first, second = native.plots
    assert not first.path.parent.exists() and not second.path.parent.exists()
    assert first.path.parent != second.path.parent
    options = dict(first.opened)
    assert Path(options.pop("OutputDirectory")) == first.path.parent
    assert options == {
        "Format": native.PLOT_FORMAT_SVG,
        "UseAuxOrigin": False,
        "Scale": 1.0,
        "ScaleSelection": 1,
        "AutoScale": False,
        "Mirror": False,
        "Negative": False,
        "PlotFrameRef": False,
        "PlotValue": True,
        "PlotReference": True,
        "PlotFPText": True,
        "BlackAndWhite": False,
        "TextMode": native.PLOT_TEXT_MODE_STROKE,
        "SvgFitPageToBoard": False,
        "A4Output": False,
        "FineScaleAdjustX": 1.0,
        "FineScaleAdjustY": 1.0,
        "WidthAdjust": 0,
        "ColorSettings": "dark colors",
    }


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ({"failure": "OpenPlotfile"}, "could not open"),
        ({"failure": "GetPlotter"}, "did not start"),
        ({"failure": "PlotLayer"}, "could not plot"),
        ({"failure": "file"}, "Could not write"),
        ({"offset": (1, 0)}, "unexpected origin"),
        ({"offset": (0, -1)}, "unexpected origin"),
        ({"mirrored": True}, "mirrored"),
    ],
)
def test_a_failed_plot_is_closed_and_can_be_repeated(
    native: SimpleNamespace, fault: dict[str, Any], message: str
) -> None:
    """KiCad writes to the board until the plot is closed."""
    plotter = SwigBackend(native).layer_plotter("dark")
    planned, native.Controller = (
        native.Controller,
        type("Bad", (native.Controller,), fault),
    )
    with pytest.raises(BackendError, match=message):
        plotter.plot("F.Cu")
    assert native.plots[0].calls.count("ClosePlot") == 1
    native.Controller = planned
    assert plotter.plot("F.Cu") == "<svg>0 in dark colors</svg>"


def test_a_plot_in_a_theme_without_colors_is_not_started(
    native: SimpleNamespace,
) -> None:
    """KiCad would plot it in black."""
    plotter = SwigBackend(native).layer_plotter("light")
    with pytest.raises(BackendError, match="color theme light"):
        plotter.plot("F.Cu")
    assert native.plots[0].calls == ["ClosePlot"]


def test_an_error_of_kicads_closes_the_plot(native: SimpleNamespace) -> None:
    """The error itself says more than one about the plot would."""
    plotter = SwigBackend(native).layer_plotter("dark")
    native.Controller.failure = "PlotLayer raises"
    with pytest.raises(RuntimeError, match="PlotLayer failed"):
        plotter.plot("F.Cu")
    assert native.plots[0].calls == ["OpenPlotfile", "PlotLayer", "ClosePlot"]
    assert not native.plots[0].path.parent.exists()


def test_a_plotter_stops_once_the_editor_has_another_board(
    native: SimpleNamespace,
) -> None:
    """The copy has that board's project on loan, which KiCad frees with it."""
    plotter = SwigBackend(native).layer_plotter("dark")
    native.GetBoard = Board
    with pytest.raises(BoardChanged):
        plotter.plot("F.Cu")
    assert native.plots == []


@pytest.mark.parametrize("name", ["In31.Cu", "GetBoard", "Top"])
def test_only_a_layer_kicad_numbers_is_plotted(
    native: SimpleNamespace, name: str
) -> None:
    """The name can also be one of the module's own functions."""
    with pytest.raises(BackendError, match=f"no layer named {name}"):
        SwigBackend(native).layer_plotter("dark").plot(name)


def test_a_board_without_edges_or_items_has_no_boxes(native: SimpleNamespace) -> None:
    """KiCad gives a box of no size for either."""
    native.GetBoard().edges = native.GetBoard().box = (0, 0, 0, 0)
    plotter = SwigBackend(native).layer_plotter("dark")
    assert (plotter.edges_nm, plotter.extent_nm) == (None, None)


@pytest.mark.parametrize("in_footprint", [False, True])
@pytest.mark.parametrize(
    ("state", "filled"),
    [
        ({}, True),
        ({"filled": False}, False),
        ({"marked": True}, False),
        ({"filled": False, "copper": False}, True),
        ({"filled": False, "rule_area": True}, True),
    ],
)
def test_zones_without_copper_need_no_filling(
    state: dict[str, bool], filled: bool, in_footprint: bool
) -> None:
    """A keepout never has any, nor has a zone on a technical layer."""
    zones = [zone(), zone(**state)]
    if in_footprint:
        board = Board(GetFootprints=[Item("(footprint)", Zones=tuple(zones))])
    else:
        board = Board(Zones=zones)
    assert zones_filled(board) is filled


def test_asking_after_the_open_boards_zones_copies_nothing(
    native: SimpleNamespace,
) -> None:
    """A review asks for each section, and copying a large board takes seconds."""
    backend = SwigBackend(native)
    assert backend.zones_filled()
    native.GetBoard().items["Zones"] = (zone(marked=True),)
    assert not backend.zones_filled()
    assert not native.parsed

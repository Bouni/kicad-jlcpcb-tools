"""Check the copies that show a design variant, in disposable KiCad processes."""

from contextlib import closing
import gc
import json
import os
from pathlib import Path
import re
import sys
from types import ModuleType, SimpleNamespace
from typing import Any
import weakref

import pytest

from tests.native_kicad_support import (
    Editor,
    _native_board,
    _native_position,
    native_bindings,
    native_runtime,
    requires_native_plotting,
)
from tests.native_wx_support import isolated_native

pytestmark = [
    pytest.mark.native_kicad,
    pytest.mark.kicad_variants,
    requires_native_plotting,
]

__all__ = ["native_bindings", "native_runtime"]


def _properties(board: Any) -> dict[str, str]:
    """Compare text values independently of KiCad's native wxString key hashes."""
    return {str(key): str(value) for key, value in dict(board.GetProperties()).items()}


def _copying(backend: Any, module: str = "detached") -> ModuleType:
    """Return a module the backend copies boards with, under its scoped name."""
    return sys.modules[f"{type(backend).__module__}.{module}"]


def test_native_plot_board_is_released_once_and_leaves_the_open_board_alone(
    request: pytest.FixtureRequest,
) -> None:
    """Each generation plots from a copy of its own, unsaved edits included."""
    if os.environ.get("KICAD_PLOT_IO_CHILD") != "1":
        pytest.importorskip("pcbnew", reason="KiCad pcbnew is unavailable")
    if isolated_native(request, "KICAD_PLOT_IO_CHILD", native="kicad"):
        return

    runtime = request.getfixturevalue("native_runtime")
    board, session = runtime.board, runtime.session
    board.SetCurrentVariant("B")
    project_id = int(board.GetProject())
    properties = _properties(board)
    source = Path(board.GetFileName())
    saved = source.read_bytes()
    project_path = source.with_suffix(".kicad_pro")
    saved_project = project_path.read_bytes()
    text = next(item for item in board.Drawings() if hasattr(item, "GetText"))
    text.SetText("Unsaved text: ${EXPORT_TEST}")
    backend = session.board_session.backend
    exporter = runtime.fabrication.Fabrication(SimpleNamespace(settings={}), backend)
    session.set_output_variant("A")
    for _ in range(20):
        snapshot, name = session.begin_generation()
        exporter.begin_generation(snapshot, name, (), session.validate_generation)
        staging = Path(exporter._generation.directory.name)
        try:
            clone = exporter.get_report_view()._copy()
            assert int(clone.this) != int(board.this)
            release = clone._jlcpcb_release
            assert release.alive, "The detached plot board must have an owner"
            _copying(backend).own(clone)
            assert clone._jlcpcb_release is release
            assert str(clone.GetCurrentVariant()) == "A"
            assert _properties(clone)["EXPORT_TEST"] == "PROJECT-TOKEN"
            assert any(
                str(item.GetText()) == "Unsaved text: ${EXPORT_TEST}"
                for item in clone.Drawings()
                if hasattr(item, "GetText")
            )
            reference = weakref.ref(clone)
            del clone
        finally:
            exporter.abort_generation()
            session.end_generation()
        assert not release.alive, "Generation cleanup did not release its board"
        gc.collect()
        assert reference() is None, "Generation cleanup retained its plot board"
        assert not staging.exists()
        assert str(board.GetCurrentVariant()) == "B"
        assert int(board.GetProject()) == project_id
        assert _properties(board) == properties
        assert source.read_bytes() == saved
        assert project_path.read_bytes() == saved_project
        session.refresh()


def test_native_view_nobody_closed_is_released_with_its_board(
    request: pytest.FixtureRequest,
) -> None:
    """A view left open by a failure does not keep its copy for good."""
    if isolated_native(request, "KICAD_PLOT_IO_CHILD", native="kicad"):
        return
    runtime = request.getfixturevalue("native_runtime")
    board = runtime.session.board_session.backend.board_view("A")._copy()
    release = board._jlcpcb_release
    gc.collect()
    assert release.alive
    del board
    gc.collect()
    assert not release.alive


def _join_on_an_inner_layer(pcbnew: ModuleType, board: Any) -> None:
    """Join a via and a through-hole pad, both without unused lands, on In1.Cu."""
    board.SetCopperLayerCount(4)
    net = pcbnew.NETINFO_ITEM(board, "SIG")
    board.Add(net)
    via = pcbnew.PCB_VIA(board)
    via.SetPosition(_native_position(pcbnew, 50, 30))
    via.SetWidth(pcbnew.FromMM(0.6))
    via.SetDrill(pcbnew.FromMM(0.3))
    via.SetNet(net)
    via.Padstack().SetUnconnectedLayerMode(
        pcbnew.UNCONNECTED_LAYER_MODE_REMOVE_EXCEPT_START_AND_END
    )
    board.Add(via)
    footprint = pcbnew.FOOTPRINT(board)
    footprint.SetReference("J1")
    pad = pcbnew.PAD(footprint)
    pad.SetNumber("1")
    pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
    pad.SetLayerSet(pcbnew.PAD.PTHMask())
    pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
    pad.SetSize(_native_position(pcbnew, 1.6, 1.6))
    pad.SetDrillSize(_native_position(pcbnew, 0.8, 0.8))
    pad.SetPosition(_native_position(pcbnew, 60, 30))
    pad.SetNet(net)
    pad.Padstack().SetUnconnectedLayerMode(pcbnew.UNCONNECTED_LAYER_MODE_REMOVE_ALL)
    footprint.Add(pad)
    board.Add(footprint)
    track = pcbnew.PCB_TRACK(board)
    track.SetStart(via.GetPosition())
    track.SetEnd(pad.GetPosition())
    track.SetLayer(pcbnew.In1_Cu)
    track.SetWidth(pcbnew.FromMM(0.2))
    track.SetNet(net)
    board.Add(track)
    # The PCB editor keeps the open board's connectivity up to date.
    board.BuildConnectivity()


def _plotted(
    pcbnew: ModuleType, board: Any, directory: Path, *layers: str
) -> dict[str, str]:
    """Plot layers as Gerber files and return their text without its dates."""
    directory.mkdir()
    controller = pcbnew.PLOT_CONTROLLER(board)
    options = controller.GetPlotOptions()
    options.SetOutputDirectory(str(directory))
    options.SetPlotFrameRef(False)
    plots = {}
    try:
        for name in layers:
            controller.SetLayer(getattr(pcbnew, name))
            assert controller.OpenPlotfile(name, pcbnew.PLOT_FORMAT_GERBER)
            assert controller.PlotLayer()
            path = Path(controller.GetPlotFileName())
            controller.ClosePlot()
            gerber = path.read_text(encoding="utf-8")
            assert "%FSLAX46Y46*%" in gerber
            plots[name] = re.sub(r"(?m)^.*(CreationDate|date \d).*\n", "", gerber)
    finally:
        controller.ClosePlot()
    return plots


def _plotted_lands(
    pcbnew: ModuleType, board: Any, directory: Path
) -> dict[str, list[tuple[float, float]]]:
    """Plot each copper layer and return where it flashes a land, in millimetres."""
    plots = _plotted(pcbnew, board, directory, "F_Cu", "In1_Cu", "In2_Cu", "B_Cu")
    # Gerber's Y axis points up; the board's points down.
    return {
        name: sorted(
            (int(x) / 1e6, -int(y) / 1e6)
            for x, y in re.findall(r"^X(-?\d+)Y(-?\d+)D03\*$", gerber, re.M)
        )
        for name, gerber in plots.items()
    }


def test_native_variant_plot_keeps_lands_that_only_a_track_joins(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    """KiCad drops an unused land by the board's connectivity, so the copy needs its own."""
    if isolated_native(request, "KICAD_PLOT_IO_CHILD", native="kicad"):
        return
    runtime = request.getfixturevalue("native_runtime")
    pcbnew, board = runtime.pcbnew, runtime.board
    _join_on_an_inner_layer(pcbnew, board)
    opened = _plotted_lands(pcbnew, board, tmp_path / "open")
    assert opened["In1_Cu"] == [(50, 30), (60, 30)]
    assert opened["In2_Cu"] == []

    view = runtime.session.board_session.backend.board_view("A")
    try:
        copy = view._copy()
        assert _plotted_lands(pcbnew, copy, tmp_path / "variant") == opened
    finally:
        view.close()


def test_native_images_keep_lands_that_only_a_track_joins(
    request: pytest.FixtureRequest,
) -> None:
    """An image of the board shows the copper it is made with, as a variant's does."""
    if isolated_native(request, "KICAD_PLOT_IO_CHILD", native="kicad"):
        return
    runtime = request.getfixturevalue("native_runtime")
    _join_on_an_inner_layer(runtime.pcbnew, runtime.board)
    backend = runtime.session.board_session.backend
    with closing(backend.board_view("A")) as view:
        for output in (backend, view):
            with closing(output.layer_plotter("_builtin_default")) as plotter:
                used, unused = plotter.plot("In1.Cu"), plotter.plot("In2.Cu")
            for x in (50, 60):
                circle = f'<circle cx="{x}.0000" cy="30.0000"'
                # Its hole is drawn on every layer.
                assert (used.count(circle), unused.count(circle)) == (2, 1)


_MASK_AND_PASTE = ("F_Mask", "B_Mask", "F_Paste", "B_Paste")

_RULES = """(version 1)
(rule everywhere (constraint solder_mask_expansion (opt 0.1mm)))
(rule by_net_class
  (constraint solder_mask_expansion (opt 0.3mm))
  (condition "A.NetClass == 'HV'"))
(rule by_component_class
  (constraint solder_paste_abs_margin (opt -0.1mm))
  (condition "A.hasComponentClass('CAPS')"))
(rule by_size
  (constraint solder_paste_rel_margin (opt -0.0001mm))
  (condition "A.hasComponentClass('CAPS')"))
"""


def _add_part(
    pcbnew: ModuleType, board: Any, reference: str, x: float, net: Any, layers: Any
) -> None:
    """Add a part with one oblong pad on ``net`` and a bare copper line."""
    footprint = pcbnew.FOOTPRINT(board)
    footprint.SetReference(reference)
    footprint.SetPosition(_native_position(pcbnew, x, 50))
    pad = pcbnew.PAD(footprint)
    pad.SetNumber("1")
    pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
    pad.SetShape(pcbnew.PAD_SHAPE_RECT)
    pad.SetSize(_native_position(pcbnew, 1, 0.6))
    pad.SetPosition(_native_position(pcbnew, x, 50))
    if layers.Contains(pcbnew.B_Cu):
        pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
        pad.SetDrillSize(_native_position(pcbnew, 0.3, 0.3))
    pad.SetLayerSet(layers)
    pad.SetNet(net)
    footprint.Add(pad)
    footprint.Add(_bare_line(pcbnew, footprint, x))
    board.Add(footprint)


def _pad_of(board: Any, reference: str) -> Any:
    """Return a part's only pad."""
    return next(iter(board.FindFootprintByReference(reference).Pads()))


def _make_custom(pcbnew: ModuleType, pad: Any) -> None:
    """Make a pad a square with an anchor much smaller than it."""
    pad.SetShape(pcbnew.PAD_SHAPE_CUSTOM)
    pad.SetAnchorPadShape(pcbnew.F_Cu, pcbnew.PAD_SHAPE_RECT)
    pad.SetSize(_native_position(pcbnew, 0.1, 0.2))
    corners = ((-0.5, -0.5), (0.5, -0.5), (0.5, 0.5), (-0.5, 0.5))
    square = pcbnew.VECTOR_VECTOR2I([_native_position(pcbnew, *at) for at in corners])
    pad.AddPrimitivePoly(pcbnew.F_Cu, square, 0, True)


def _bare_line(pcbnew: ModuleType, parent: Any, x: float) -> Any:
    """Draw a copper line with a solder mask opening."""
    line = pcbnew.PCB_SHAPE(parent, pcbnew.SHAPE_T_SEGMENT)
    line.SetStart(_native_position(pcbnew, x, 52))
    line.SetEnd(_native_position(pcbnew, x + 1, 52))
    line.SetWidth(pcbnew.FromMM(0.2))
    line.SetLayer(pcbnew.F_Cu)
    line.SetHasSolderMask(True)
    return line


def _open_with_rules(
    pcbnew: ModuleType, board: Any, directory: Path, rules: str = _RULES
) -> Any:
    """Save the board to a project of its own with rules and classes, and open it.

    KiCad reads a project's file once, so this one must hold its classes first.
    """
    directory.mkdir()
    path = directory / "ruled.kicad_pcb"
    pcbnew.PCB_IO_MGR.Save(pcbnew.PCB_IO_MGR.KICAD_SEXP, str(path), board)
    capacitors = {
        "component_class": "CAPS",
        "conditions_operator": "ALL",
        "conditions": {"REFERENCE": {"primary": "C*"}},
    }
    project = {
        "meta": {"version": 3},
        "net_settings": {
            "meta": {"version": 5},
            "classes": [
                {"name": "Default", "priority": 2147483647},
                {"name": "HV", "priority": 0},
            ],
            "netclass_patterns": [{"netclass": "HV", "pattern": "MAINS*"}],
        },
        "component_class_settings": {
            "meta": {"version": 0},
            "assignments": [capacitors],
        },
    }
    path.with_suffix(".kicad_pro").write_text(json.dumps(project), encoding="utf-8")
    path.with_suffix(".kicad_dru").write_text(rules, encoding="utf-8")
    opened = pcbnew.LoadBoard(str(path))
    assert opened is not None
    return opened


def test_native_variant_plot_follows_the_projects_mask_and_paste_rules(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    """Net and component classes included, which the rules' conditions may name."""
    if isolated_native(request, "KICAD_PLOT_IO_CHILD", native="kicad"):
        return
    runtime = request.getfixturevalue("native_runtime")
    pcbnew = runtime.pcbnew
    mains = pcbnew.NETINFO_ITEM(runtime.board, "MAINS_L")
    signal = pcbnew.NETINFO_ITEM(runtime.board, "SIG")
    runtime.board.Add(mains)
    runtime.board.Add(signal)
    _add_part(pcbnew, runtime.board, "J5", 50, mains, pcbnew.PAD.PTHMask())
    _add_part(pcbnew, runtime.board, "C5", 60, signal, pcbnew.PAD.SMDMask())
    _add_part(pcbnew, runtime.board, "C6", 80, signal, pcbnew.PAD.SMDMask())
    _make_custom(pcbnew, _pad_of(runtime.board, "C6"))
    runtime.board.Add(_bare_line(pcbnew, runtime.board, 70))
    track = pcbnew.PCB_TRACK(runtime.board)
    track.SetStart(_native_position(pcbnew, 50, 55))
    track.SetEnd(_native_position(pcbnew, 60, 55))
    track.SetLayer(pcbnew.B_Cu)
    track.SetWidth(pcbnew.FromMM(0.2))
    track.SetNet(mains)
    track.SetHasSolderMask(True)
    runtime.board.Add(track)
    # Since KiCad 10.0.9 the rules set the mask openings of vias as well.
    via = pcbnew.PCB_VIA(runtime.board)
    via.SetPosition(_native_position(pcbnew, 60, 55))
    via.SetWidth(pcbnew.FromMM(0.6))
    via.SetDrill(pcbnew.FromMM(0.3))
    via.SetFrontTentingMode(pcbnew.TENTING_MODE_NOT_TENTED)
    via.SetBackTentingMode(pcbnew.TENTING_MODE_NOT_TENTED)
    via.SetNet(signal)
    runtime.board.Add(via)
    board = _open_with_rules(pcbnew, runtime.board, tmp_path / "ruled")
    pads = {reference: _pad_of(board, reference) for reference in ("J5", "C5", "C6")}
    assert {
        reference: (
            pad.GetSolderMaskExpansion(pcbnew.F_Mask),
            tuple(pad.GetSolderPasteMargin(pcbnew.F_Paste)),
        )
        for reference, pad in pads.items()
    } == {
        "J5": (300000, (0, 0)),
        "C5": (100000, (-200000, -160000)),
        # More than half its anchor, which is KiCad's limit for any other shape.
        "C6": (100000, (-110000, -120000)),
    }
    backend = type(runtime.session.board_session.backend)(Editor(pcbnew, board))
    # KiCad plots the mask another way if its webs have a minimum width.
    for web in (0, pcbnew.FromMM(0.1)):
        board.GetDesignSettings().m_SolderMaskMinWidth = web
        opened = _plotted(pcbnew, board, tmp_path / f"open{web}", *_MASK_AND_PASTE)
        for variant in ("", "A"):
            directory = tmp_path / f"variant{variant}{web}"
            view = backend.board_view(variant)
            try:
                plots = _plotted(pcbnew, view._copy(), directory, *_MASK_AND_PASTE)
            finally:
                view.close()
            assert plots == opened
        after = _plotted(pcbnew, board, tmp_path / f"after{web}", *_MASK_AND_PASTE)
        assert after == opened


def test_native_variant_plot_names_the_net_class_of_a_pad(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    """The project assigns it, and a text on the silkscreen can say which it is."""
    if isolated_native(request, "KICAD_PLOT_IO_CHILD", native="kicad"):
        return
    runtime = request.getfixturevalue("native_runtime")
    pcbnew = runtime.pcbnew
    net = pcbnew.NETINFO_ITEM(runtime.board, "MAINS_L")
    runtime.board.Add(net)
    _add_part(pcbnew, runtime.board, "J5", 50, net, pcbnew.PAD.SMDMask())
    text = pcbnew.PCB_TEXT(runtime.board)
    text.SetText("${J5:NET_CLASS(1)}")
    text.SetLayer(pcbnew.F_SilkS)
    text.SetPosition(_native_position(pcbnew, 50, 45))
    runtime.board.Add(text)
    board = _open_with_rules(pcbnew, runtime.board, tmp_path / "ruled")
    assert str(_pad_of(board, "J5").GetNetClassName()).startswith("HV")
    opened = _plotted(pcbnew, board, tmp_path / "open", "F_SilkS")
    backend = type(runtime.session.board_session.backend)(Editor(pcbnew, board))
    for variant in ("", "A"):
        view = backend.board_view(variant)
        try:
            directory = tmp_path / f"variant{variant}"
            assert _plotted(pcbnew, view._copy(), directory, "F_SilkS") == opened
        finally:
            view.close()
    assert _plotted(pcbnew, board, tmp_path / "after", "F_SilkS") == opened

    def images() -> list[str]:
        """Plot the board's silkscreen and a variant's, without the time in them."""
        plots = []
        with closing(backend.board_view("A")) as view:
            for output in (backend, view):
                with closing(output.layer_plotter("_builtin_default")) as plotter:
                    plot = plotter.plot("F.SilkS")
                plots.append(re.sub(r"(?s)<title>.*?</title>", "", plot))
        return plots

    named = images()
    text = next(
        item
        for item in board.Drawings()
        if hasattr(item, "GetText") and "NET_CLASS" in str(item.GetText())
    )
    shown = str(text.GetShownText(True))
    assert shown.startswith("HV")
    text.SetText(shown)
    assert images() == named


def _add_dimensions(pcbnew: ModuleType, board: Any) -> list[Any]:
    """Draw some in the board's units, one in a part, and some with a variable."""
    part = pcbnew.FOOTPRINT(board)
    board.Add(part)
    dimensions = []
    for y, parent, units, text in (
        (30, board, pcbnew.DIM_UNITS_MODE_AUTOMATIC, ""),
        (40, board, pcbnew.DIM_UNITS_MODE_AUTOMATIC, "${EXPORT_TEST}"),
        (50, board, pcbnew.DIM_UNITS_MODE_MM, "${EXPORT_TEST}"),
        (60, part, pcbnew.DIM_UNITS_MODE_AUTOMATIC, ""),
    ):
        dimension = pcbnew.PCB_DIM_ALIGNED(parent)
        dimension.SetLayer(pcbnew.F_SilkS)
        dimension.SetStart(_native_position(pcbnew, 50, y))
        dimension.SetEnd(_native_position(pcbnew, 100.8, y))
        dimension.SetHeight(pcbnew.FromMM(3))
        parent.Add(dimension)
        dimension.SetUnitsMode(units)
        if text:
            dimension.SetOverrideTextEnabled(True)
            dimension.SetOverrideText(text)
            dimension.SetTextPositionMode(pcbnew.DIM_TEXT_POSITION_INLINE)
        dimensions.append(dimension)
    return dimensions


@pytest.mark.parametrize("edited", [False, True])
def test_native_copies_draw_dimensions_as_the_open_board_does(
    request: pytest.FixtureRequest, tmp_path: Path, edited: bool
) -> None:
    """KiCad works out their units, and the gap for their text, on each change."""
    if isolated_native(request, "KICAD_PLOT_IO_CHILD", native="kicad"):
        return
    runtime = request.getfixturevalue("native_runtime")
    pcbnew, board = runtime.pcbnew, runtime.board
    dimensions = _add_dimensions(pcbnew, board)
    if edited:
        board.SetUserUnits(pcbnew.EDA_UNITS_INCH)
        for dimension in dimensions:
            dimension.UpdateUnits()
        assert str(dimensions[0].GetText()) == "2.0000 in"
    else:  # As the editor has a file it just opened.
        filename = str(tmp_path / "opened.kicad_pcb")
        pcbnew.PCB_IO_MGR.Save(pcbnew.PCB_IO_MGR.KICAD_SEXP, filename, board)
        project = Path(board.GetFileName()).with_suffix(".kicad_pro")
        Path(filename).with_suffix(".kicad_pro").write_bytes(project.read_bytes())
        board = pcbnew.LoadBoard(filename)
        board.SetUserUnits(pcbnew.EDA_UNITS_INCH)

    def silkscreen(shown: Any, name: str) -> list[str]:
        """Plot it, in no order: KiCad's writer sorts what a copy is read from."""
        plots = _plotted(pcbnew, shown, tmp_path / name, "F_SilkS")
        return sorted(plots["F_SilkS"].splitlines())

    opened = silkscreen(board, "open")
    backend = type(runtime.session.board_session.backend)(Editor(pcbnew, board))
    view = backend.board_view("A")
    try:
        assert silkscreen(view._copy(), "copy") == opened
    finally:
        view.close()
    with closing(backend.layer_plotter("_builtin_default")) as plotter:
        assert silkscreen(plotter._board, "images") == opened
    assert silkscreen(board, "after") == opened


def test_native_view_draws_a_dimension_that_names_its_own_variant(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    """The gap in its line is for that name, whichever variant the editor shows."""
    if isolated_native(request, "KICAD_PLOT_IO_CHILD", native="kicad"):
        return
    runtime = request.getfixturevalue("native_runtime")
    pcbnew, board = runtime.pcbnew, runtime.board
    variant = "A long name"
    board.AddVariant(variant)
    dimensions = _add_dimensions(pcbnew, board)
    dimensions[1].SetOverrideText("${VARIANT}")
    plots = []
    backend = type(runtime.session.board_session.backend)(Editor(pcbnew, board))
    for current in ("", variant):
        board.SetCurrentVariant(current)
        for dimension in dimensions:
            dimension.Update()
        with closing(backend.board_view(variant)) as view:
            name = f"from-{current or 'default'}"
            plots.append(_plotted(pcbnew, view._copy(), tmp_path / name, "F_SilkS"))
    opened = _plotted(pcbnew, board, tmp_path / "open", "F_SilkS")
    assert [sorted(plot["F_SilkS"].splitlines()) for plot in plots] == [
        sorted(opened["F_SilkS"].splitlines())
    ] * 2


@pytest.mark.parametrize("kind", ["zone", "teardrop", "keepout"])
def test_native_view_tells_that_copper_can_be_outdated(
    request: pytest.FixtureRequest, tmp_path: Path, kind: str
) -> None:
    """KiCad saves neither its mark on a zone nor the UUID of a teardrop."""
    if isolated_native(request, "KICAD_PLOT_IO_CHILD", native="kicad"):
        return
    runtime = request.getfixturevalue("native_runtime")
    pcbnew, board = runtime.pcbnew, runtime.board
    drawn = pcbnew.ZONE(board)
    drawn.SetLayer(pcbnew.F_Cu)
    drawn.Outline().NewOutline()
    for x, y in ((50, 30), (60, 30), (60, 40), (50, 40)):
        drawn.Outline().Append(_native_position(pcbnew, x, y))
    drawn.SetIsRuleArea(kind == "keepout")
    board.Add(drawn)
    if kind == "teardrop":  # Python can only read one from a file.
        path = tmp_path / "teardrop.kicad_pcb"
        pcbnew.PCB_IO_MGR.Save(pcbnew.PCB_IO_MGR.KICAD_SEXP, str(path), board)
        before, zone = path.read_text(encoding="utf-8").split("(zone", 1)
        teardrop = "(attr (teardrop (type padvia)))"
        zone = re.sub(r'\(uuid "[^"]+"\)', teardrop, zone, count=1)
        path.write_text(f"{before}(zone{zone}", encoding="utf-8")
        board = pcbnew.LoadBoard(str(path))
    (edited,) = board.Zones()
    assert edited.IsTeardropArea() is (kind == "teardrop")
    backend = type(runtime.session.board_session.backend)(Editor(pcbnew, board))
    backend.refill_zones()

    def read(name: str) -> tuple[bool, tuple[str, ...], dict[str, str]]:
        """Return what a view says of its zones, and what it plots of them."""
        with closing(backend.board_view("A")) as view:
            facts = view.copper_facts(frozenset(), lambda _arc, _lands: False)
            plots = _plotted(pcbnew, view._copy(), tmp_path / name, "F_Cu")
            context = tuple(sorted(facts.context_records))
            return view.zones_filled(), context, plots

    filled, context, plots = read("filled")
    assert filled
    edited.SetNeedRefill(True)
    outdated = read("outdated")
    assert outdated[2] == plots, "The mark changes no copper"
    if kind == "keepout":  # KiCad fills none, so its mark would never go.
        assert outdated == (True, context, plots)
        return
    assert not outdated[0]
    assert outdated[1] != context, "An approval would hold, with its images"
    backend.refill_zones()
    assert read("refilled") == (True, context, plots)


def test_native_rules_for_one_side_of_a_through_pad_are_refused(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    """A pad of the copy can be given one margin, so a plot would be wrong."""
    if isolated_native(request, "KICAD_PLOT_IO_CHILD", native="kicad"):
        return
    runtime = request.getfixturevalue("native_runtime")
    pcbnew = runtime.pcbnew
    net = pcbnew.NETINFO_ITEM(runtime.board, "SIG")
    runtime.board.Add(net)
    _add_part(pcbnew, runtime.board, "J5", 50, net, pcbnew.PAD.PTHMask())
    rules = (
        '(version 1)\n(rule front (layer "F.Mask")'
        " (constraint solder_mask_expansion (opt 0.1mm)))\n"
    )
    board = _open_with_rules(pcbnew, runtime.board, tmp_path / "ruled", rules)
    backend = type(runtime.session.board_session.backend)(Editor(pcbnew, board))
    with pytest.raises(RuntimeError, match="front and the back of pad 1 of J5"):
        backend.board_view("A")


def test_native_copy_of_a_very_large_board(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    """KiCad writes the copy's text as one line and aborts reading one so long."""
    if isolated_native(request, "KICAD_PLOT_IO_CHILD", native="kicad"):
        return
    runtime = request.getfixturevalue("native_runtime")
    pcbnew = runtime.pcbnew
    # Text that looks like the places a line may be broken, and an escaped quote.
    text = '\\")(" µ)(' * 10_000
    quoted = json.dumps(text, ensure_ascii=False)
    texts = "\n".join(
        f'(gr_text {quoted} (at {x} 10) (layer "F.SilkS"))' for x in range(170)
    )
    source = tmp_path / "large.kicad_pcb"
    source.write_text(
        f"(kicad_pcb (version {pcbnew.SEXPR_BOARD_FILE_VERSION}) "
        f'(generator "pcbnew")\n{texts}\n)',
        encoding="utf-8",
    )
    board = pcbnew.LoadBoard(str(source))
    swig = type(runtime.session.board_session.backend)
    copies = _copying(runtime.session.board_session.backend, "board_view")
    content = copies._board_content(board, pcbnew)
    assert max(map(len, content.split("\n"))) > 16_000_000
    view = swig(Editor(pcbnew, board)).board_view("")
    try:
        copied = [str(item.GetText()) for item in view._copy().Drawings()]
    finally:
        view.close()
    assert copied == [text] * 170

    # A line cannot be broken within an item, so one this long cannot be copied.
    longest = pcbnew.PCB_TEXT(board)
    longest.SetText("x" * 16_000_000)
    board.Add(longest)
    with pytest.raises(RuntimeError, match="too long"):
        swig(Editor(pcbnew, board)).board_view("")


@pytest.mark.parametrize("start", ["cold", "warm", "reopened"])
def test_native_project_variables_remain_separate(
    request: pytest.FixtureRequest, tmp_path: Path, start: str
) -> None:
    """Actual project files supply distinct values through save/reopen and copies."""
    if isolated_native(request, "KICAD_PROJECT_COPY_CHILD", native="kicad"):
        return
    bindings = request.getfixturevalue("native_bindings")
    pcbnew = bindings.pcbnew
    if start == "warm":
        default = pcbnew.BOARD()
        assert default is not None
    runtime = request.getfixturevalue("native_runtime")
    second_path = tmp_path / "second"
    second_path.mkdir()
    second = _native_board(pcbnew, second_path, "SECOND-TOKEN")
    boards = [runtime.board, second]
    swig = type(runtime.session.board_session.backend)
    copies = _copying(runtime.session.board_session.backend)
    assert int(boards[0].GetProject()) != int(boards[1].GetProject())
    for board, token in zip(boards, ("PROJECT-TOKEN", "SECOND-TOKEN")):
        filename = Path(board.GetFileName())
        project = filename.with_suffix(".kicad_pro")
        assert json.loads(project.read_text())["text_variables"]["EXPORT_TEST"] == token
        board.SynchronizeProperties()
        assert _properties(board)["EXPORT_TEST"] == token
        assert pcbnew.SaveBoard(str(filename), board)
        if start == "reopened":
            board = pcbnew.LoadBoard(str(filename))
            copies.own(board)
            board.SynchronizeProperties()
            assert _properties(board)["EXPORT_TEST"] == token
        board.SetCurrentVariant("B")
        saved, saved_project = filename.read_bytes(), project.read_bytes()
        identity = int(board.GetProject())
        backend = swig(Editor(pcbnew, board))
        exporter = runtime.fabrication.Fabrication(
            SimpleNamespace(settings={}), backend
        )
        exporter.begin_generation(
            runtime.read(board, f"project-{token}"),
            "A",
            (),
            backend.snapshot,
        )
        try:
            clone = exporter.get_report_view()._copy()
            assert int(clone.GetProject()) == identity
            assert _properties(clone)["EXPORT_TEST"] == token
            assert str(clone.GetCurrentVariant()) == "A"
            del clone
        finally:
            exporter.abort_generation()
        gc.collect()
        assert int(board.GetProject()) == identity
        assert _properties(board)["EXPORT_TEST"] == token
        assert str(board.GetCurrentVariant()) == "B"
        assert filename.read_bytes() == saved
        assert project.read_bytes() == saved_project


@pytest.mark.parametrize("copper_layers", [2, 6])
@pytest.mark.parametrize("fonts", ["pending", "retained"])
def test_native_copy_preserves_fonts_layers_and_groups(
    request: pytest.FixtureRequest, tmp_path: Path, copper_layers: int, fonts: str
) -> None:
    """Formatting preserves font data, custom layers, through pads, and nested groups."""
    if isolated_native(request, "KICAD_FORMAT_COPY_CHILD", native="kicad"):
        return
    runtime = request.getfixturevalue("native_runtime")
    pcbnew = runtime.pcbnew
    swig = type(runtime.session.board_session.backend)
    copies = _copying(runtime.session.board_session.backend, "board_view")
    parse_board = _copying(runtime.session.board_session.backend).parse_board
    content = (
        f'(kicad_pcb (version {pcbnew.SEXPR_BOARD_FILE_VERSION}) (generator "pcbnew")'
        '(gr_text "Embedded font" (at 10 10) (layer "F.SilkS")'
        '(effects (font (face "DejaVu Sans") (size 1 1))))(embedded_fonts yes))'
    )
    source = tmp_path / "fonts.kicad_pcb"
    source.write_text(content, encoding="utf-8")
    board = parse_board(content, "fixture", pcbnew)
    if fonts == "retained":
        formatter = pcbnew.STRING_FORMATTER()
        writer = pcbnew.PCB_IO_KICAD_SEXPR()
        writer.FormatBoardToFormatter(formatter, board)
        content = formatter.GetString().replace(
            "(embedded_fonts yes)", "(embedded_fonts no)"
        )
        assert "(embedded_files" in content, "The fixture must contain a real font"
        source.write_text(content, encoding="utf-8")
        board = parse_board(content, "fixture", pcbnew)
    board.SetFileName(str(source))
    board.SetCopperLayerCount(copper_layers)
    board.SetLayerName(pcbnew.F_Cu, "Custom front")
    board.SetLayerName(pcbnew.F_Fab, "Custom fab")
    footprint = pcbnew.FOOTPRINT(board)
    footprint.SetReference("J1")
    pad = pcbnew.PAD(footprint)
    pad.SetNumber("1")
    pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
    pad.SetLayerSet(pcbnew.LSET.AllCuMask())
    footprint.Add(pad)
    board.Add(footprint)
    inner, outer = pcbnew.PCB_GROUP(board), pcbnew.PCB_GROUP(board)
    inner.SetName("inner")
    outer.SetName("outer")
    inner.AddItem(footprint)
    outer.AddItem(inner)
    board.Add(inner)
    board.Add(outer)
    before = copies._board_content(board, pcbnew)
    assert ("(embedded_files" in before) is (fonts == "retained")
    saved = source.read_bytes()
    view = swig(Editor(pcbnew, board)).board_view("")
    clone = view._copy()
    assert clone.GetCopperLayerCount() == copper_layers
    assert str(clone.GetLayerName(pcbnew.F_Cu)) == "Custom front"
    assert str(clone.GetLayerName(pcbnew.F_Fab)) == "Custom fab"
    cloned_pad = next(iter(clone.FindFootprintByReference("J1").Pads()))
    assert tuple(cloned_pad.GetLayerSet().Seq()) == tuple(pad.GetLayerSet().Seq())
    assert clone.GroupsSanityCheck() == ""
    assert {str(group.GetName()) for group in clone.Groups()} == {"inner", "outer"}
    assert {
        str(group.GetName()): {
            str(member.m_Uuid.AsString()) for member in group.GetItems()
        }
        for group in clone.Groups()
    } == {
        "inner": {str(footprint.m_Uuid.AsString())},
        "outer": {str(inner.m_Uuid.AsString())},
    }
    assert copies._board_content(clone, pcbnew) == before
    assert not view.board_changed()
    assert source.read_bytes() == saved

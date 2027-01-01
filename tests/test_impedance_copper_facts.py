"""Copper KiCad's file text rounds or omits is read exactly from its getters."""

from dataclasses import replace
from math import inf, nan, nextafter
from types import SimpleNamespace
from typing import Any

import pytest

from impedance.board_snapshot import BoardSnapshotError, arc_needs_outline, sample_arc
from kicad_backend import BackendError
from kicad_backend.records import CopperLand, CopperTrack, CoupledNets
from kicad_backend.swig import copper

from .impedance_snapshot_support import read_board, snapshot_board
from .test_impedance_text_context import NativeText


def _fixture(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, dict[str, Any]]:
    """Keep formatting fixed so exact getters, not rounded text, prove changes."""
    state: dict[str, Any] = {
        "rotation": 0.1,
        "flashed": True,
        "size": (500_000, 700_000),
        "center": (1_000_000, 2_000_000),
        "shape": 1,
        "number": "1",
        "polygons": ((((0, 0), (100, 0), (100, 100)),),),
    }

    def point(value: tuple[int, int]) -> Any:
        return SimpleNamespace(x=value[0], y=value[1])

    pad = SimpleNamespace(
        m_Uuid=SimpleNamespace(AsString=lambda: "pad-id"),
        GetNetname=lambda: "USB_P",
        GetNumber=lambda: state["number"],
        FlashLayer=lambda layer: state["flashed"] and layer == 0,
        GetSize=lambda layer: point(state["size"]),
        ShapePos=lambda layer: point(state["center"]),
        GetShape=lambda layer: state["shape"],
        GetOrientationDegrees=lambda: state["rotation"],
    )
    footprint = SimpleNamespace(
        m_Uuid=SimpleNamespace(AsString=lambda: "footprint-id"),
        GetClass=lambda: "FOOTPRINT",
        Pads=lambda: (pad,),
        GetFields=lambda: (),
        GraphicalItems=lambda: (),
    )
    board = SimpleNamespace(
        GetTracks=lambda: (),
        GetFootprints=lambda: (footprint,),
        GetDrawings=lambda: (),
        GetEnabledLayers=lambda: SimpleNamespace(CuStack=lambda: (0, 31)),
    )

    class Formatter:
        """Represent native decimal formatting that hides exact getter changes."""

        def Format(self, item: Any) -> None:
            """Keep the record constant while effective native getter values change."""

        def GetStringOutput(self, clear: bool) -> str:
            """Return fixed text for the independently mutable native fixture."""
            return '(footprint "fixture" (pad "1" smd rect (at 1 2 0.1)))'

    module = SimpleNamespace(
        PCB_IO_KICAD_SEXPR=Formatter,
        F_Cu=0,
        B_Cu=31,
        PAD_SHAPE_RECT=1,
    )
    monkeypatch.setattr(
        copper, "read_coupled_nets", lambda _board, _check: CoupledNets()
    )
    monkeypatch.setattr(copper, "_polygons", lambda *args, **kwargs: state["polygons"])
    return board, module, state


@pytest.mark.parametrize(
    "change", ["rotation", "flashed", "size", "center", "shape", "number", "polygons"]
)
def test_effective_copper_changes_are_not_hidden_by_identical_serialized_records(
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    """Every native copper value affecting the snapshot remains a dependency."""
    board, module, state = _fixture(monkeypatch)
    if change == "polygons":
        state["shape"] = 99
    before = snapshot_board(board, module)
    state[change] = {
        "rotation": nextafter(0.1, 1.0),
        "flashed": False,
        "size": (500_001, 700_000),
        "center": (1_000_001, 2_000_000),
        "shape": 99,
        "number": "2",
        "polygons": ((((0, 0), (101, 0), (100, 100)),),),
    }[change]
    assert snapshot_board(board, module) != before


def test_a_layer_kicad_cannot_answer_for_leaves_the_others_lands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unknown land is left out, so the copper it might cover is reviewed."""
    board, module, _state = _fixture(monkeypatch)
    pad = next(iter(next(iter(board.GetFootprints())).Pads()))

    def flash(layer: int) -> bool:
        if layer:
            raise RuntimeError("no answer for this layer")
        return True

    monkeypatch.setattr(pad, "FlashLayer", flash)
    assert [land.layer for land in read_board(board, module).facts.lands] == ["F.Cu"]


@pytest.mark.parametrize("size", [(500_000, 0), (0, 700_000)])
def test_a_pad_without_an_area_is_no_land(
    monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    """KiCad flashes a pad whatever its size."""
    board, module, state = _fixture(monkeypatch)
    state["size"] = size
    assert read_board(board, module).facts.lands == ()


@pytest.mark.parametrize(
    ("radius", "kept"), [(250_000, True), (250_001, False), (-1, False)]
)
def test_a_pad_whose_corners_do_not_fit_it_is_no_land(
    monkeypatch: pytest.MonkeyPatch, radius: int, kept: bool
) -> None:
    """What such corners cover is not known."""
    board, module, state = _fixture(monkeypatch)
    pad = next(iter(next(iter(board.GetFootprints())).Pads()))
    module.PAD_SHAPE_ROUNDRECT = state["shape"] = 4
    monkeypatch.setattr(
        pad, "GetRoundRectCornerRadius", lambda _layer: radius, raising=False
    )
    lands = read_board(board, module).facts.lands
    assert [land.corner_radius_nm for land in lands] == [radius] * kept


@pytest.mark.parametrize(("width", "kept"), [(600_000, True), (0, False)])
def test_a_via_without_a_width_is_no_land(
    monkeypatch: pytest.MonkeyPatch, width: int, kept: bool
) -> None:
    """KiCad 10 can give a via another width on each layer."""
    board, module, _state = _fixture(monkeypatch)
    via = SimpleNamespace(
        m_Uuid=SimpleNamespace(AsString=lambda: "via-id"),
        GetClass=lambda: "PCB_VIA",
        GetNetname=lambda: "USB_P",
        GetPosition=lambda: SimpleNamespace(x=0, y=0),
        GetWidth=lambda _layer: width,
        FlashLayer=lambda layer: layer == 0,
    )
    monkeypatch.setattr(board, "GetTracks", lambda: (via,))
    lands = read_board(board, module).facts.lands
    assert [land.uuid for land in lands if land.kind == "via"] == ["via-id"] * kept


@pytest.mark.parametrize(
    ("layer_ids", "names", "message"),
    [
        (None, {}, "cannot enumerate"),
        ((0, 0), {0: "F.Cu"}, "invalid copper-layer stack"),
        ((0, 5), {0: "F.Cu", 5: "F.SilkS"}, "invalid copper-layer stack"),
        ((0, 5), None, "Cannot resolve copper layer 5"),
    ],
)
def test_a_layer_stack_kicad_does_not_make_clear_stops_the_read(
    monkeypatch: pytest.MonkeyPatch, layer_ids: Any, names: Any, message: str
) -> None:
    """Copper on a layer without a name could not be told from other copper."""
    board, module, _state = _fixture(monkeypatch)
    stack = {} if layer_ids is None else {"CuStack": lambda: layer_ids}
    board.GetEnabledLayers = lambda: SimpleNamespace(**stack)
    if names is not None:
        module.LayerName = names.get
    with pytest.raises(BackendError, match=message):
        copper.copper_layers(board, module)


def test_text_shown_on_a_boards_copper_is_a_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A changed variable shows on the copper though the text's own record stays."""
    board, module, _state = _fixture(monkeypatch)
    text = NativeText("copper-text", "${VERSION}")
    text.style = ("F.Cu", 0, 1000)
    board.GetDrawings = lambda: (text,)
    module.LayerName = {0: "F.Cu", 31: "B.Cu"}.get
    before = snapshot_board(board, module)
    text.context["VERSION"] = "revision C"
    assert snapshot_board(board, module) != before


def test_exact_arc_radius_is_not_hidden_by_identical_points_or_serialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bind optional native arc radius bits independently from sampled geometry."""
    board, module, state = _fixture(monkeypatch)
    state["arc_radius"] = 1000.0
    arc = SimpleNamespace(
        GetClass=lambda: "PCB_ARC",
        GetLayer=lambda: 0,
        GetWidth=lambda: 100,
        GetStart=lambda: SimpleNamespace(x=0, y=0),
        GetMid=lambda: SimpleNamespace(x=0, y=1000),
        GetEnd=lambda: SimpleNamespace(x=1000, y=1000),
        GetPosition=lambda: SimpleNamespace(x=500, y=500),
        GetRadius=lambda: state["arc_radius"],
        GetNetname=lambda: "USB_P",
        m_Uuid=SimpleNamespace(AsString=lambda: "native-arc"),
    )
    monkeypatch.setattr(board, "GetTracks", lambda: (arc,))
    original = snapshot_board(board, module)
    state["arc_radius"] = nextafter(state["arc_radius"], float("inf"))
    changed = snapshot_board(board, module)
    assert changed.traces[0].points == original.traces[0].points
    assert (
        changed.traces[0].native_arc_radius_nm
        != original.traces[0].native_arc_radius_nm
    )


@pytest.mark.parametrize("radius", [nan, inf, 0.0, -1.0])
def test_a_radius_that_is_none_is_not_given(
    monkeypatch: pytest.MonkeyPatch, radius: float
) -> None:
    """KiCad gives an arc whose points are on one line no usable radius."""
    board, module, _state = _arc_landing_fixture(monkeypatch)
    arc = next(iter(board.GetTracks()))
    monkeypatch.setattr(arc, "GetRadius", lambda: radius)
    (track,) = read_board(board, module).facts.tracks
    assert (track.arc_center_nm, track.arc_radius_nm) == ((50, 0), None)


def test_an_arc_needs_its_outline_for_what_a_polygon_land_covers() -> None:
    """A polygon can reach past the size KiCad gives for the pad."""
    arc = CopperTrack("arc", "F.Cu", "CLK", 10, (900, 0), (1000, 0), (950, 50))
    corners = ((-100, -100), (1100, -100), (1100, 100), (-100, 100))
    land = CopperLand(
        *("pad", "pad", "F.Cu", "CLK", "polygon", (0, 0), (100, 100)),
        polygons=((corners,),),
    )
    assert arc_needs_outline(arc, (land,))
    assert not arc_needs_outline(replace(arc, end_nm=(1200, 0)), (land,))


def test_an_arc_of_too_many_segments_is_refused() -> None:
    """A thin arc of a huge radius would take more points than can be drawn."""
    far = 2_000_000_000_000
    with pytest.raises(BoardSnapshotError, match="too large to render"):
        sample_arc((far, 0), (0, far), (-far, 0), 1)


def _arc_landing_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, Any, dict[str, Any]]:
    """Keep definitions fixed while effective landing and arc copper can change."""
    board, module, state = _fixture(monkeypatch)
    state.update(
        layer=0,
        net="USB_P",
        arc_calls=[],
        arc_error=None,
        arc_polygons=((((-5, -5), (105, -5), (105, 55), (-5, 55)),),),
    )
    pad = next(iter(next(iter(board.GetFootprints())).Pads()))
    monkeypatch.setattr(pad, "GetNetname", lambda: state["net"], raising=False)
    arc = SimpleNamespace(
        GetClass=lambda: "PCB_ARC",
        GetLayer=lambda: state["layer"],
        GetWidth=lambda: 10,
        GetStart=lambda: SimpleNamespace(x=0, y=0),
        GetMid=lambda: SimpleNamespace(x=50, y=50),
        GetEnd=lambda: SimpleNamespace(x=100, y=0),
        GetPosition=lambda: SimpleNamespace(x=50, y=0),
        GetRadius=lambda: 50.0,
        GetNetname=lambda: "USB_P",
        m_Uuid=SimpleNamespace(AsString=lambda: "effective-arc"),
    )
    monkeypatch.setattr(board, "GetTracks", lambda: (arc,))

    def polygons(item: Any, *args: Any, **kwargs: Any) -> Any:
        """Expose the effective native perimeter independently of item formatting."""
        if item is arc:
            state["arc_calls"].append((args, kwargs))
            if state["arc_error"] is not None:
                raise state["arc_error"]
            return state["arc_polygons"]
        return state["polygons"]

    monkeypatch.setattr(copper, "_polygons", polygons)
    return board, module, state


def test_an_arc_away_from_every_land_is_not_traced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """KiCad takes milliseconds to trace an arc, and no land could cover this one."""
    board, module, state = _arc_landing_fixture(monkeypatch)
    assert not snapshot_board(board, module).traces[0].copper_polygons
    assert state["arc_calls"] == []


@pytest.mark.parametrize("change", ["center", "size", "flashed", "net", "layer"])
def test_an_arc_is_traced_once_a_land_could_cover_it(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """Each read decides from the lands as they are, whatever the file text says."""
    board, module, state = _arc_landing_fixture(monkeypatch)
    state["center"] = (50, 0)
    initial, updated = {
        "center": ((1_000_000, 2_000_000), (50, 0)),
        "size": ((1, 1), (500_000, 700_000)),
        "flashed": (False, True),
        "net": ("OTHER", "USB_P"),
        "layer": (31, 0),
    }[change]
    state[change] = initial
    assert not snapshot_board(board, module).traces[0].copper_polygons
    assert state["arc_calls"] == []
    state[change] = updated
    trace = snapshot_board(board, module).traces[0]
    assert trace.copper_polygons == state["arc_polygons"]


def test_an_arc_kicad_cannot_trace_has_no_outline_until_it_can(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without an outline, no land is proven to cover the arc."""
    board, module, state = _arc_landing_fixture(monkeypatch)
    state["center"] = (50, 0)
    original = snapshot_board(board, module)
    state["arc_error"] = RuntimeError("native perimeter unavailable")
    assert not snapshot_board(board, module).traces[0].copper_polygons
    state["arc_error"] = None
    assert snapshot_board(board, module) == original


def test_an_unexpected_error_while_tracing_an_arc_stops_the_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only what KiCad's getters raise stands for an outline they can't give."""
    board, module, state = _arc_landing_fixture(monkeypatch)
    state["center"] = (50, 0)
    state["arc_error"] = OSError("perimeter failed")
    with pytest.raises(OSError, match="perimeter failed"):
        snapshot_board(board, module)


@pytest.mark.parametrize("arc", [False, True])
def test_tracks_are_read_by_getters_without_formatting_them(
    monkeypatch: pytest.MonkeyPatch,
    arc: bool,
) -> None:
    """KiCad's text of a track is not needed, and formatting each one is slow."""
    board, module, state = _fixture(monkeypatch)
    state["width"] = 100_000
    state["end_x"] = 1_000_000
    track = SimpleNamespace(
        GetClass=lambda: "PCB_ARC" if arc else "PCB_TRACK",
        GetLayer=lambda: 0,
        GetWidth=lambda: state["width"],
        GetStart=lambda: SimpleNamespace(x=0, y=0),
        GetEnd=lambda: SimpleNamespace(x=state["end_x"], y=1_000_000),
        GetPosition=lambda: SimpleNamespace(x=500_000, y=500_000),
        GetRadius=lambda: 500_000.0,
        GetNetname=lambda: "USB_P",
        m_Uuid=SimpleNamespace(AsString=lambda: "native-track"),
    )
    if arc:
        track.GetMid = lambda: SimpleNamespace(x=0, y=1_000_000)
    monkeypatch.setattr(board, "GetTracks", lambda: (track,))

    def format_context_only(self: Any, item: Any) -> None:
        if item is track:
            raise AssertionError(
                "Only vias and what surrounds the copper are formatted"
            )

    monkeypatch.setattr(module.PCB_IO_KICAD_SEXPR, "Format", format_context_only)
    original = snapshot_board(board, module)
    state["width"] += 1
    state["end_x"] += 1
    assert snapshot_board(board, module) != original

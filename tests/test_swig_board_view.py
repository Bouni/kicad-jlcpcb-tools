"""The SWIG backend's view of a design variant, over stand-ins for KiCad's objects."""

from collections.abc import Callable
from contextlib import nullcontext
from copy import copy as shallow_copy, deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import MagicMock

import pytest

from kicad_backend import BackendError, BoardChanged, Unsupported
from kicad_backend.swig import SwigBackend, board_view, detached

from .swig_copy_doubles import Net
from .swig_doubles import editor

_F_CU, _F_MASK, _B_CU, _B_MASK, _F_PASTE, _B_PASTE = 0, 1, 2, 3, 13, 15
_RECT, _CUSTOM = 1, 6


class _Item:
    """A board item KiCad gives mask margins, by its rules, its own or the board's.

    ``rules`` holds a length and, for paste, a share of the item's size, by
    layer. A parsed copy of an item has none.
    """

    kind = "PCB_TRACK"

    def __init__(
        self, uuid: str, layer: int = _F_CU, opening: bool = True, x: int = 0
    ) -> None:
        self.m_Uuid = SimpleNamespace(AsString=lambda: uuid)
        self.layer, self.opening, self.x = layer, opening, x
        self.rules: dict[int, tuple[int, float]] = {}
        self.mask: Optional[int] = None
        self.board = SimpleNamespace(m_SolderMaskExpansion=0)

    def parsed(self, board: Any) -> Any:
        copied = shallow_copy(self)
        copied.rules, copied.board = {}, board
        return copied

    def GetClass(self) -> str:
        return self.kind

    def Cast(self) -> Any:
        assert self.kind != "PCB_TEXT", "The bindings may have no such class"
        return self

    def GetLayer(self) -> int:
        return self.layer

    def GetStart(self) -> SimpleNamespace:
        return SimpleNamespace(x=self.x, y=0)

    def HasSolderMask(self) -> bool:
        return self.opening

    def GetSolderMaskExpansion(self, layer: int = _F_MASK) -> int:
        if layer in self.rules:
            return self.rules[layer][0]
        return self.board.m_SolderMaskExpansion if self.mask is None else self.mask

    def SetLocalSolderMaskMargin(self, margin: int) -> None:
        assert type(margin) is int, "KiCad takes nothing else"
        self.mask = margin


class _Via(_Item):
    """A via, whose rules KiCad heeds since 10.0.9, but no margin of its own."""

    HasSolderMask = None

    def __init__(self, uuid: str, *openings: int, width: int = 600) -> None:
        super().__init__(uuid)
        self.openings, self.width = openings, width

    def IsOnLayer(self, layer: int) -> bool:
        return layer in self.openings

    def GetSolderMaskExpansion(self, layer: int = _F_MASK) -> int:
        length, _share = self.rules.get(layer, (self.board.m_SolderMaskExpansion, 0.0))
        return max(length, -self.width // 2)

    def as_track(self) -> int:
        return self.GetSolderMaskExpansion()


class _OldVia(_Via):
    """A via before KiCad 10.0.9, which follows rules only where taken for a track."""

    def GetSolderMaskExpansion(self, layer: int = _F_MASK) -> int:
        return self.board.m_SolderMaskExpansion

    def as_track(self) -> int:
        return _Item.GetSolderMaskExpansion(self)


class _Track:
    @staticmethod
    def GetSolderMaskExpansion(item: Any) -> int:
        return item.as_track()


class _Shape(_Item):
    kind = "PCB_SHAPE"


class _Text(_Item):
    kind = "PCB_TEXT"
    HasSolderMask = None


class _Dimension(_Item):
    """A dimension in inches, drawn with its text; a parsed copy is in millimetres."""

    kind = "PCB_DIM_ALIGNED"
    units, text, lines, updates = 0, "2.0000 in", "lines for its text", 0

    def parsed(self, board: Any) -> Any:
        copied = super().parsed(board)
        copied.units, copied.lines = 1, "lines for its variable"
        return copied

    def GetUnits(self) -> int:
        return self.units

    def GetShownText(self, _allow_extra: bool) -> str:
        return self.text

    def SetUnits(self, value: int) -> None:
        self.units = value

    def Update(self) -> None:
        self.lines, self.updates = _Dimension.lines, self.updates + 1

    def TransformShapeToPolygon(self, outlines: Any, *_args: Any) -> None:
        outlines.Format = lambda _as_code: self.lines


class _Pad(_Item):
    """A pad on some layers; ``back`` is its size there if not the same as in front.

    ``custom`` holds the copper layers where its shape is a custom one, whose
    size is its anchor's.
    """

    kind = "PAD"

    def __init__(
        self,
        uuid: str,
        layers: tuple[int, ...],
        size: tuple[int, int] = (1000, 600),
        back: Optional[tuple[int, int]] = None,
        number: str = "1",
        custom: tuple[int, ...] = (),
    ) -> None:
        super().__init__(uuid)
        self.layers, self.sizes, self.number = layers, (size, back or size), number
        self.custom = custom
        self.paste: Optional[int] = None
        self.share: Optional[float] = None

    def IsOnLayer(self, layer: int) -> bool:
        return layer in self.layers

    def GetSize(self, copper: int) -> SimpleNamespace:
        assert copper in self.layers, "Each side of a pad can have its own size"
        x, y = self.sizes[copper == _B_CU]
        return SimpleNamespace(x=x, y=y)

    def GetShape(self, copper: int) -> int:
        assert copper in self.layers, "Each side of a pad can have its own shape"
        return _CUSTOM if copper in self.custom else _RECT

    def GetNumber(self) -> str:
        return self.number

    def GetParentFootprint(self) -> SimpleNamespace:
        return SimpleNamespace(GetReference=lambda: "J5")

    def GetSolderMaskExpansion(self, layer: int = _F_MASK) -> int:
        size = self.GetSize(_F_CU if layer == _F_MASK else _B_CU)
        return max(super().GetSolderMaskExpansion(layer), -min(size.x, size.y) // 2)

    def GetSolderPasteMargin(self, layer: int) -> SimpleNamespace:
        own = (self.paste or 0, self.share or 0.0)
        length, share = self.rules.get(layer, own)
        copper = _F_CU if layer == _F_PASTE else _B_CU
        size, custom = self.GetSize(copper), self.GetShape(copper) == _CUSTOM

        def margin(side: int) -> int:
            part = side * share
            rounded = int(part + 0.5) if part >= 0 else int(part - 0.5)
            whole = length + rounded
            return whole if custom else max(whole, -(side // 2))

        return SimpleNamespace(x=margin(size.x), y=margin(size.y))

    def SetLocalSolderPasteMargin(self, margin: int) -> None:
        assert type(margin) is int, "KiCad takes nothing else"
        self.paste = margin

    def SetLocalSolderPasteMarginRatio(self, share: float) -> None:
        assert type(share) is float, "KiCad takes nothing else"
        self.share = share


class _Zone:
    """A filled zone, which a parsed copy does not say is to be filled again."""

    def __init__(self, marked: bool = False, copper: bool = True) -> None:
        self.marked, self.copper = marked, copper

    def parsed(self, _board: Any) -> "_Zone":
        return _Zone(copper=self.copper)

    def IsOnCopperLayer(self) -> bool:
        return True

    def GetIsRuleArea(self) -> bool:
        return not self.copper

    def IsFilled(self) -> bool:
        return True

    def NeedRefill(self) -> bool:
        return self.marked

    def SetNeedRefill(self, value: bool) -> None:
        self.marked = value


class _Part:
    """A footprint with its pads, graphics and zones."""

    def __init__(
        self, uuid: str, x: int, *items: _Item, zones: tuple[_Zone, ...] = ()
    ) -> None:
        self.m_Uuid = SimpleNamespace(AsString=lambda: uuid)
        self.x, self.items, self.zones = x, items, zones

    def parsed(self, board: Any) -> "_Part":
        copied = shallow_copy(self)
        copied.items = tuple(item.parsed(board) for item in self.items)
        copied.zones = tuple(zone.parsed(board) for zone in self.zones)
        return copied

    def Zones(self) -> tuple[_Zone, ...]:
        return self.zones

    def GetPosition(self) -> SimpleNamespace:
        return SimpleNamespace(x=self.x, y=0)

    def Pads(self) -> list[_Item]:
        return [item for item in self.items if isinstance(item, _Pad)]

    def GraphicalItems(self) -> list[_Item]:
        return [item for item in self.items if not isinstance(item, _Pad)]


@pytest.fixture
def native(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Open a board on variant B, whose content is the text variables it has."""
    state = SimpleNamespace(clones=[], destroyed=[], failure="")
    project = SimpleNamespace(
        variables={"REVISION": "unsaved revision"}, settings="source"
    )

    class Board:
        def __init__(self) -> None:
            self.thisown = False
            self.this = len(state.clones) + 1
            self.variant = "B"
            self.filename = str(tmp_path / "board.kicad_pcb")
            self.project = project
            self.properties = {"REVISION": "saved revision"}
            self.settings = SimpleNamespace(m_SolderMaskExpansion=0)
            self.tracks: list[Any] = []
            self.drawings: list[Any] = []
            self.footprints: list[Any] = []
            self.zones: list[Any] = []
            self.nets = {name: Net(name) for name in ("", "MAINS_L")}

        @staticmethod
        def __swig_destroy__(pointer: int) -> None:
            assert pointer not in state.destroyed
            state.destroyed.append(pointer)

        def GetFileName(self) -> str:
            return self.filename

        def SetFileName(self, value: str) -> None:
            self.filename = value

        def GetProject(self) -> Any:
            return self.project

        def SetProject(self, value: Any, reference_only: bool) -> None:
            assert reference_only is True
            if state.failure == "project":
                raise RuntimeError("project unavailable")
            self.project = value

        def SetCurrentVariant(self, name: str) -> None:
            self.variant = "" if state.failure == "variant" else name

        def GetCurrentVariant(self) -> str:
            return self.variant

        def BuildConnectivity(self) -> bool:
            return state.failure != "connectivity"

        def SynchronizeProperties(self) -> None:
            if state.failure == "properties":
                raise RuntimeError("properties unavailable")
            self.properties = dict(self.project.variables)

        def GetProperties(self) -> dict[str, str]:
            return self.properties

        def GetDesignSettings(self) -> Any:
            return self.settings

        def GetNetsByName(self) -> dict[str, Net]:
            return self.nets

        def FindNet(self, name: str) -> Optional[Net]:
            return self.nets.get(name)

        def Tracks(self) -> list[Any]:
            return self.tracks

        def Drawings(self) -> list[Any]:
            return self.drawings

        def Footprints(self) -> list[Any]:
            return self.footprints

        def GetFootprints(self) -> list[Any]:
            return self.footprints

        def Zones(self) -> list[Any]:
            return self.zones

    source = Board()
    source.this = 0
    # KiCad saves only the nets that something is on.
    for name in ("MAINS_L", "UNUSED"):
        source.nets[name] = Net(name, "HV")
    Path(source.filename).write_bytes(b"original PCB bytes")
    monkeypatch.setattr(
        board_view,
        "_board_content",
        lambda board, *_args: json.dumps(board.properties),
    )

    class IO:
        def DoLoad(self, document: str, *_args: Any) -> Any:
            clone = Board()
            clone.properties = json.loads(document)
            clone.project = None
            clone.filename = ""
            for name in ("tracks", "drawings", "footprints", "zones"):
                items = reversed(getattr(source, name))  # KiCad writes them sorted.
                setattr(clone, name, [item.parsed(clone.settings) for item in items])
            clone.settings.m_SolderMaskExpansion = (
                state.source.settings.m_SolderMaskExpansion
            )
            state.clones.append(clone)
            return clone

    pcbnew = editor(source)
    pcbnew.PCB_IO_KICAD_SEXPR = IO
    pcbnew.PAD, pcbnew.PCB_VIA, pcbnew.PCB_TRACK = _Pad, _Via, _Track
    pcbnew.F_Cu, pcbnew.F_Mask, pcbnew.F_Paste = _F_CU, _F_MASK, _F_PASTE
    pcbnew.SHAPE_POLY_SET, pcbnew.ERROR_INSIDE = SimpleNamespace, 0
    pcbnew.B_Cu, pcbnew.B_Mask, pcbnew.B_Paste = _B_CU, _B_MASK, _B_PASTE
    pcbnew.PAD_SHAPE_CUSTOM = _CUSTOM
    pcbnew.STRING_LINE_READER = lambda content, _source: content
    state.backend = SwigBackend(pcbnew)
    state.source, state.project, state.pcbnew = source, project, pcbnew
    return state


@pytest.mark.parametrize("name", ["", "A"])
def test_a_view_leaves_the_open_board_alone_and_is_released_once(
    native: SimpleNamespace, name: str
) -> None:
    """The copy has the board's name and project, and the project's unsaved text."""
    source_before = deepcopy(native.source.__dict__)
    project_before = deepcopy(native.project.__dict__)
    view = native.backend.board_view(name)
    clone = view._copy()
    assert clone.GetCurrentVariant() == name
    assert clone.GetFileName() == native.source.GetFileName()
    assert clone.GetProject() is native.project
    assert clone.GetProperties() == native.project.variables
    assert clone.nets == {"": Net(""), "MAINS_L": Net("MAINS_L", "HV")}
    assert not clone.thisown
    assert native.source.__dict__ == source_before
    assert native.project.__dict__ == project_before
    assert Path(native.source.filename).read_bytes() == b"original PCB bytes"
    view.close()
    view.close()
    assert native.destroyed == [clone.this]
    assert not clone._jlcpcb_release.alive
    with pytest.raises(RuntimeError, match="closed"):
        view._copy()


@pytest.mark.parametrize(
    "failure", ["variant", "connectivity", "project", "properties", "marks"]
)
def test_a_view_that_cannot_be_made_releases_its_copy(
    native: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """At once, although the failure's traceback still refers to the copy."""
    native.failure = failure
    if failure == "marks":
        native.source.zones = [_Zone(marked=True)]
        fail = MagicMock(side_effect=RuntimeError("marks failed"))
        monkeypatch.setattr(_Zone, "SetNeedRefill", fail)
    with pytest.raises(RuntimeError) as caught:
        native.backend.board_view("A")
    assert caught.value.__traceback__ is not None
    assert native.destroyed == [native.clones[0].this]
    assert not native.clones[0]._jlcpcb_release.alive
    assert native.source.variant == "B"
    assert native.project.settings == "source"


@pytest.mark.parametrize("in_part", [False, True], ids=["board", "part"])
def test_a_copy_says_that_the_boards_copper_can_be_outdated(
    native: SimpleNamespace, in_part: bool
) -> None:
    """KiCad gives a teardrop no UUID, so nothing tells which zone was marked."""
    zones = [_Zone(), _Zone(marked=True), _Zone(copper=False)]
    if in_part:
        native.source.footprints = [_Part("f1", 1, zones=tuple(zones))]
    else:
        native.source.zones = zones

    view = native.backend.board_view("A")

    copy = view._copy()
    copied = copy.footprints[0].zones if in_part else copy.zones
    marks = sorted((zone.copper, zone.marked) for zone in copied)
    assert marks == [(False, False), (True, True), (True, True)]
    assert not view.zones_filled()
    assert [zone.marked for zone in zones] == [False, True, False]


def test_a_marked_keepout_marks_no_zone_of_a_copy(native: SimpleNamespace) -> None:
    """KiCad never fills one, so its mark would stay."""
    native.source.zones = [_Zone(), _Zone(marked=True, copper=False)]
    view = native.backend.board_view("A")
    assert [zone.marked for zone in view._copy().zones] == [False, False]
    assert view.zones_filled()


def _pads(board: Any) -> dict[int, Any]:
    """Return the first pad of each part, by the part's place."""
    return {part.x: part.Pads()[0] for part in board.footprints}


def test_a_copy_is_plotted_with_the_margins_of_the_open_board(
    native: SimpleNamespace,
) -> None:
    """Which its rules decide, for each track, shape and pad with an opening."""
    track, covered = _Item("t1"), _Item("t2", opening=False)
    line, inner = _Shape("s1", _B_CU), _Shape("s2", layer=4)
    printed, plain = _Shape("s3"), _Shape("s4", opening=False)
    chip = _Pad("p1", (_F_CU, _F_MASK, _F_PASTE))
    under = _Pad("p2", (_B_CU, _B_MASK, _B_PASTE))
    hole = _Pad("p3", (_F_CU, _B_CU, _F_MASK, _B_MASK))
    source = native.source
    source.tracks = [track, covered]
    source.drawings = [_Text("x1"), line, inner, plain]
    source.footprints = [
        _Part("f1", 1, chip, printed, _Text("x2")),
        _Part("f2", 2, under),
        _Part("f3", 3, hole),
    ]
    for number, item in enumerate((track, covered, line, inner, printed, plain), 1):
        item.rules = {_F_MASK: (number, 0.0)}
    chip.rules = {_F_MASK: (10, 0.0), _F_PASTE: (-20, -0.1)}
    under.rules = {_B_MASK: (-30, 0.0), _B_PASTE: (-40, 0.0)}
    hole.rules = {_F_MASK: (50, 0.0), _B_MASK: (50, 0.0)}

    copied = native.backend.board_view("A")._copy()
    assert [item.mask for item in copied.tracks] == [None, 1]
    assert [item.mask for item in copied.drawings] == [None, None, 3, None]
    assert [item.mask for item in copied.footprints[2].items] == [10, 5, None]
    pads = _pads(copied)
    assert vars(pads[1].GetSolderPasteMargin(_F_PASTE)) == {"x": -120, "y": -80}
    assert pads[2].GetSolderMaskExpansion(_B_MASK) == -30
    assert vars(pads[2].GetSolderPasteMargin(_B_PASTE)) == {"x": -40, "y": -40}
    assert pads[3].mask == 50
    items = (track, line, printed, chip, under, hole)
    assert [item.mask for item in items] == [None] * 6, "The open board was changed"


def test_an_item_already_right_keeps_its_margins(native: SimpleNamespace) -> None:
    """KiCad wrote them with the item, so the copy's pad has its share as it was."""
    pad = _Pad("p1", (_F_CU, _F_MASK, _F_PASTE))
    pad.mask, pad.paste, pad.share = 7, -8, -0.1
    native.source.footprints = [_Part("f1", 1, pad)]
    copied = _pads(native.backend.board_view("A")._copy())[1]
    assert (copied.mask, copied.paste, copied.share) == (7, -8, -0.1)


def _assert_same_paste(copied: _Pad, pad: _Pad) -> None:
    """Allow a nanometre of rounding, but no opening where the pad has none."""
    for layer in {_F_PASTE, _B_PASTE}.intersection(pad.layers):
        size = pad.GetSize(_F_CU if layer == _F_PASTE else _B_CU)
        got, want = copied.GetSolderPasteMargin(layer), pad.GetSolderPasteMargin(layer)
        for side in ("x", "y"):
            margin, length = getattr(want, side), getattr(size, side)
            allowed = 0 if margin == -(length // 2) else 1
            assert abs(getattr(got, side) - margin) <= allowed


@pytest.mark.parametrize(
    ("size", "length", "share"),
    [
        ((1000, 1000), -50, -0.2),  # Square: both come out the same.
        ((1000, 600), 0, 0.05),
        ((1000, 600), -290, -0.05),  # The short side is clamped at half of it.
        ((1000, 600), -900, 0.0),  # So are both.
        ((1010, 1009), -3, -0.4),
        ((2265, 2465), 43, 0.1),  # Both shares end in half a nanometre.
    ],
)
def test_a_paste_margin_is_the_open_boards_to_a_nanometre(
    native: SimpleNamespace, size: tuple[int, int], length: int, share: float
) -> None:
    """KiCad takes a length and a share of the size, and tells only their sum."""
    pad = _Pad("p1", (_F_CU, _F_PASTE), size)
    pad.rules = {_F_PASTE: (length, share)}
    native.source.footprints = [_Part("f1", 1, pad)]
    _assert_same_paste(_pads(native.backend.board_view("A")._copy())[1], pad)


def test_a_part_repeated_with_its_uuids_is_told_apart_by_its_place(
    native: SimpleNamespace,
) -> None:
    """A script makes a panel so, and each board of one can have its own nets."""
    pads = [_Pad("p1", (_F_CU, _F_MASK)) for _ in range(2)]
    pads[0].rules, pads[1].rules = {_F_MASK: (10, 0.0)}, {_F_MASK: (20, 0.0)}
    native.source.footprints = [_Part("f1", 1, pads[0]), _Part("f1", 2, pads[1])]
    copied = _pads(native.backend.board_view("A")._copy())
    assert {place: pad.mask for place, pad in copied.items()} == {1: 10, 2: 20}


def test_a_repeated_parts_shapes_are_told_apart_too(native: SimpleNamespace) -> None:
    """They are found by the part's place like its pads."""
    shapes = [_Shape("s1"), _Shape("s1")]
    shapes[0].rules, shapes[1].rules = {_F_MASK: (10, 0.0)}, {_F_MASK: (20, 0.0)}
    native.source.footprints = [
        _Part("f1", place, shape) for place, shape in enumerate(shapes, 1)
    ]
    copied = native.backend.board_view("A")._copy()
    assert {part.x: part.items[0].mask for part in copied.footprints} == {1: 10, 2: 20}


def test_tracks_with_one_uuid_are_told_apart_by_place(native: SimpleNamespace) -> None:
    """A script can copy a track without giving it a UUID of its own."""
    native.source.tracks = [_Item("t1", x=1), _Item("t1", x=2)]
    for track in native.source.tracks:
        track.rules = {_F_MASK: (track.x * 10, 0.0)}
    copied = native.backend.board_view("A")._copy()
    assert {track.x: track.mask for track in copied.tracks} == {1: 10, 2: 20}


def test_items_that_cannot_be_told_apart_are_refused_if_rules_set_them_apart(
    native: SimpleNamespace,
) -> None:
    """One of them would be plotted with the other's margin."""
    tracks = [_Item("t1"), _Item("t1")]
    tracks[0].rules = tracks[1].rules = {_F_MASK: (10, 0.0)}
    native.source.tracks = tracks
    copied = native.backend.board_view("A")._copy()
    assert [track.mask for track in copied.tracks] == [10, 10]
    tracks[1].rules = {_F_MASK: (20, 0.0)}
    with pytest.raises(BackendError, match="share a UUID .* open it again"):
        native.backend.board_view("A")
    assert native.destroyed == [native.clones[1].this]


def test_items_the_copy_has_right_already_need_not_be_told_apart(
    native: SimpleNamespace,
) -> None:
    """Without rules, a board is copied whatever UUIDs it has."""
    tracks = [_Item("t1") for _ in range(3)]
    tracks[1].mask = tracks[2].mask = 200
    native.source.tracks = tracks
    copied = native.backend.board_view("A")._copy()
    assert [track.mask for track in copied.tracks] == [200, 200, None]


def test_a_pad_gets_only_the_margins_the_copy_has_wrong(
    native: SimpleNamespace,
) -> None:
    """Its others are as the board has them."""
    pads = [_Pad(uuid, (_F_CU, _F_MASK, _F_PASTE)) for uuid in ("p1", "p2")]
    pads[0].rules, pads[1].rules = {_F_MASK: (10, 0.0)}, {_F_PASTE: (20, 0.0)}
    native.source.footprints = [_Part("f1", 1, *pads)]
    copied = native.backend.board_view("A")._copy().footprints[0].Pads()
    assert [(pad.mask, pad.paste) for pad in copied] == [(10, None), (None, 20)]


def test_a_pad_is_found_though_the_copy_lost_its_number(
    native: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KiCad reads none for a hole without plating, which a footprint can give one."""

    def parsed(pad: _Pad, board: Any) -> Any:
        copied = _Item.parsed(pad, board)
        copied.number = ""
        return copied

    monkeypatch.setattr(_Pad, "parsed", parsed, raising=False)
    pad = _Pad("p1", (_F_CU, _F_MASK))
    pad.rules = {_F_MASK: (10, 0.0)}
    native.source.footprints = [_Part("f1", 1, pad)]
    assert _pads(native.backend.board_view("A")._copy())[1].mask == 10


def test_vias_get_their_margin_as_the_copys_board_margin(
    native: SimpleNamespace,
) -> None:
    """The other items that follow the board's then get the old one as their own."""
    vias = [_Via("v1", _F_MASK), _Via("v2", _B_MASK, width=100), _Via("v3")]
    for via in vias:
        via.rules = {_F_MASK: (-200, 0.0)}
    vias[2].rules = {_F_MASK: (7, 0.0)}  # It is tented, so nothing is plotted by it.
    track, pad = _Item("t1"), _Pad("p1", (_F_CU, _F_MASK))
    native.source.tracks = [*vias, track]
    native.source.footprints = [_Part("f1", 1, pad)]
    copied = native.backend.board_view("A")._copy()
    track_copied, _tented, small, large = copied.tracks
    assert (large.GetSolderMaskExpansion(), small.GetSolderMaskExpansion()) == (
        -200,
        -50,
    )
    assert track_copied.GetSolderMaskExpansion() == 0
    assert _pads(copied)[1].GetSolderMaskExpansion() == 0
    assert native.source.settings.m_SolderMaskExpansion == 0


def test_items_that_follow_the_boards_margin_get_none_of_their_own(
    native: SimpleNamespace,
) -> None:
    """Without rules for them, they are as the board has them."""
    pad = _Pad("p1", (_F_CU, _F_MASK, _F_PASTE))
    tracks = [_Item("t1"), _Via("v1", _F_MASK)]
    for item in (pad, *tracks):
        item.board = native.source.settings
    native.source.settings.m_SolderMaskExpansion = 5
    native.source.tracks = tracks
    native.source.footprints = [_Part("f1", 1, pad)]
    copied = native.backend.board_view("A")._copy()
    assert copied.settings.m_SolderMaskExpansion == 5
    pad = _pads(copied)[1]
    assert [item.mask for item in (*copied.tracks, pad)] == [None] * 3
    assert (pad.paste, pad.share) == (None, None)


def test_a_via_taken_for_a_track_has_its_rules_margin(
    native: SimpleNamespace,
) -> None:
    """Before KiCad 10.0.9, which does so on a board with a least mask web width."""
    vias = [_OldVia("v1", _F_MASK), _OldVia("v2", _F_MASK), _OldVia("v3", _F_MASK)]
    native.source.settings.m_SolderMaskExpansion = 5
    for number, via in enumerate(vias, 1):
        via.rules, via.board = {_F_MASK: (10 * number, 0.0)}, native.source.settings
    native.source.tracks = vias
    copied = native.backend.board_view("A")._copy()
    assert [via.as_track() for via in copied.tracks] == [30, 20, 10]
    assert [via.GetSolderMaskExpansion() for via in copied.tracks] == [5] * 3


def test_a_via_open_only_on_the_back_gets_its_margin_too(
    native: SimpleNamespace,
) -> None:
    """KiCad has one margin for both sides of a via."""
    via = _Via("v1", _B_MASK)
    via.rules = {_F_MASK: (30, 0.0)}
    native.source.tracks = [via]
    copied = native.backend.board_view("A")._copy()
    assert copied.tracks[0].GetSolderMaskExpansion() == 30


@pytest.mark.parametrize("margins", [(10, 20), (20, 10), (0, 10)])
def test_vias_with_different_margins_are_refused(
    native: SimpleNamespace, margins: tuple[int, int]
) -> None:
    """The copy's vias can follow only one."""
    native.source.tracks = [_Via("v1", _F_MASK), _Via("v2", _F_MASK)]
    for via, margin in zip(native.source.tracks, margins):
        via.rules = {_F_MASK: (margin, 0.0)}
    with pytest.raises(Unsupported, match="vias different solder mask margins"):
        native.backend.board_view("A")
    assert native.destroyed == [native.clones[0].this]


def test_a_copy_with_an_item_the_open_board_lacks_is_refused(
    native: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There is no telling what margin it needs."""
    native.source.tracks = [_Item("t1")]
    monkeypatch.setattr(_Item, "parsed", lambda _item, _board: _Item("t2"))
    with pytest.raises(BackendError, match="does not match"):
        native.backend.board_view("A")
    assert native.destroyed == [native.clones[0].this]


@pytest.mark.parametrize(
    ("front", "back"), [(_F_MASK, _B_MASK), (_F_PASTE, _B_PASTE)], ids=["mask", "paste"]
)
def test_a_pad_with_a_margin_for_each_side_is_refused(
    native: SimpleNamespace, front: int, back: int
) -> None:
    """KiCad's bindings set one for both, and a plot by that would be wrong."""
    pad = _Pad("p1", (_F_CU, _B_CU, front, back))
    native.source.footprints = [_Part("f1", 1, pad)]
    for rules in ({front: (10, 0.0)}, {back: (10, 0.0)}):
        pad.rules = rules
        with pytest.raises(Unsupported, match="the back of pad 1 of J5 different"):
            native.backend.board_view("A")
    pad.number = ""
    with pytest.raises(Unsupported, match="the back of a pad of J5 different"):
        native.backend.board_view("A")
    assert native.destroyed == [clone.this for clone in native.clones]


@pytest.mark.parametrize("board", [0, -400])
@pytest.mark.parametrize("sizes", [(1000, 800), (800, 1000)])
def test_a_pad_with_a_size_for_each_side_can_have_one_margin(
    native: SimpleNamespace, sizes: tuple[int, int], board: int
) -> None:
    """KiCad limits it to minus half of each, so the two sides differ in the end."""
    front, back = sizes
    layers = (_F_CU, _B_CU, _F_MASK, _B_MASK)
    pad = _Pad("p1", layers, (front, front), (back, back))
    pad.rules = {_F_MASK: (-2000, 0.0), _B_MASK: (-2000, 0.0)}
    native.source.settings.m_SolderMaskExpansion = board
    native.source.footprints = [_Part("f1", 1, pad)]
    copied = _pads(native.backend.board_view("A")._copy())[1]
    assert copied.GetSolderMaskExpansion(_F_MASK) == -(front // 2)
    assert copied.GetSolderMaskExpansion(_B_MASK) == -(back // 2)


@pytest.mark.parametrize(
    ("sizes", "rule"),
    [
        (((1000, 600), (1000, 1000)), (5, -0.1)),
        (((1000, 1000), (1000, 600)), (5, -0.1)),
        (((1000, 1000), (2000, 2000)), (0, -0.1)),
        (((1000, 1000), (2000, 2000)), (100, -0.1)),  # The front's margin is 0.
        (((1000, 1001), (3000, 3000)), (0, -0.1)),  # The front's share rounds to 0.
        # KiCad takes off no more than half a size, here of the smallest and of two.
        (((600, 1000), (800, 800)), (-290, -0.05)),
        (((1500, 1500), (600, 900)), (-400, 0.0)),
        (((600, 700), (1000, 1000)), (-400, 0.02)),
        (((500, 500), (1000, 1000)), (-400, 0.2)),
        (((1000, 2000), (3000, 3000)), (700, -1.0)),  # The larger two.
        (((3000, 2000), (1000, 1000)), (-1600, 0.5)),  # The smaller two.
        (((1001, 600), (801, 1502)), (0, -0.6)),  # Of all of them.
        (((1000, 1000), (1601, 2203)), (300, -0.75)),
        # A nanometre above the limit is an opening for KiCad to plot.
        (((2260000, 320000), (660000, 660000)), (-585000, 0.0)),
    ],
)
def test_a_pad_with_a_size_for_each_side_can_have_one_paste_rule(
    native: SimpleNamespace,
    sizes: tuple[tuple[int, int], tuple[int, int]],
    rule: tuple[int, float],
) -> None:
    """The rule's length and share are told from the sizes farthest apart."""
    pad = _Pad("p1", (_F_CU, _B_CU, _F_PASTE, _B_PASTE), *sizes)
    pad.rules = {_F_PASTE: rule, _B_PASTE: rule}
    native.source.footprints = [_Part("f1", 1, pad)]
    _assert_same_paste(_pads(native.backend.board_view("A")._copy())[1], pad)


@pytest.mark.parametrize("back", [(), (_B_CU, _B_PASTE)], ids=["front", "both"])
@pytest.mark.parametrize(
    ("anchor", "land", "rule"),
    [
        ((100, 200), (100, 200), (-100, -0.1)),
        ((100, 100), (100, 100), (-100, -0.1)),
        ((0, 0), (1000, 600), (-600, -0.1)),
        ((100, 200), (1000, 600), (-700, 0.1)),
        ((100, 100), (1000, 600), (-700, 0.0)),
        ((1000, 1000), (3000, 4000), (0, -0.7)),
        ((1000, 1000), (3000, 4000), (200, -0.6)),
        ((1000, 1000), (100, 3000), (0, -0.5)),
        ((1000, 1000), (100, 3000), (0, -0.7)),
    ],
)
def test_a_custom_pads_paste_margin_can_be_more_than_half_its_anchor(
    native: SimpleNamespace,
    anchor: tuple[int, int],
    land: tuple[int, int],
    rule: tuple[int, float],
    back: tuple[int, ...],
) -> None:
    """KiCad limits only the back's here, whose shape is not a custom one."""
    pad = _Pad("p1", (_F_CU, _F_PASTE, *back), anchor, land, custom=(_F_CU,))
    pad.rules = {_F_PASTE: rule, _B_PASTE: rule}
    native.source.footprints = [_Part("f1", 1, pad)]
    _assert_same_paste(_pads(native.backend.board_view("A")._copy())[1], pad)


def test_a_copys_text_is_broken_only_between_its_items() -> None:
    """KiCad's reader takes a line of limited length, and text as it stands."""
    parsed: list[str] = []
    pcbnew = SimpleNamespace(
        STRING_LINE_READER=lambda content, _name: parsed.append(content),
        PCB_IO_KICAD_SEXPR=lambda: SimpleNamespace(DoLoad=lambda *_args: MagicMock()),
    )
    content = '(a "1)(2 \\")(\\\\")(b "\\\\")(c)(d ")("(e)(f))'
    detached.parse_board(content, "copy", pcbnew)
    assert parsed == ['(a "1)(2 \\")(\\\\")\n(b "\\\\")\n(c)\n(d ")("(e)\n(f))']


def test_a_board_with_too_long_an_item_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """KiCad would abort rather than fail, so it is not asked to read the copy."""
    monkeypatch.setattr(detached, "_LINE_LIMIT", 20)
    pcbnew = MagicMock()
    # KiCad counts bytes and the line's end, 19 of them here and then 20.
    detached.parse_board('(a "' + "µ" * 6 + '")\n(b)', "copy", pcbnew)
    pcbnew.reset_mock()
    with pytest.raises(BackendError, match="too long"):
        detached.parse_board('(a "x' + "µ" * 6 + '")\n(b)', "copy", pcbnew)
    assert pcbnew.mock_calls == []


class _Native:
    """An object of the open board whose every read is announced, then answered.

    What a read returns can point into the board too, so that is another one.
    A tuple or a dict stands for data that is used without asking in between.
    """

    def __init__(self, read: Any, on_read: Callable[[str], None]) -> None:
        self._read, self._on_read = read, on_read

    @property
    def __class__(self) -> type:
        return type(self._read)

    @property
    def this(self) -> Any:
        """Return the address, which KiCad's objects have among their attributes."""
        return self.__getattr__("this")

    def _answered(self, value: Any) -> Any:
        if value is None or isinstance(value, (bool, int, str, tuple, dict)):
            return value
        return _Native(value, self._on_read)

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._read, name)
        if not callable(value):
            self._on_read(name)
            return self._answered(value)

        def call(*args: Any) -> Any:
            self._on_read(name)
            return self._answered(value(*args))

        return call

    def __len__(self) -> int:
        self._on_read("len")
        return len(self._read)

    def __getitem__(self, index: int) -> Any:
        self._on_read(f"item {index}")
        return self._answered(self._read[index])


def _open_board() -> Any:
    """Return a board with an item of each kind whose margins are read."""
    layers = {0: "front", 2: "back"}
    pad = _Pad("p1", (_F_CU, _B_CU, _F_MASK, _B_MASK, _F_PASTE, _B_PASTE))
    part = _Part("f1", 1, pad, _Shape("s2"), _Text("x1"))
    return SimpleNamespace(
        this=7,
        m_Uuid=SimpleNamespace(AsString=lambda: "board-uuid"),
        GetFileName=lambda: "board.kicad_pcb",
        GetProject=SimpleNamespace,
        GetDesignSettings=object,
        GetPageSettings=object,
        GetTitleBlock=object,
        GetProperties=object,
        GetLayerType=layers.get,
        # The board's own set, as KiCad's is, so using it reads the board.
        GetEnabledLayers=lambda: SimpleNamespace(used=str, Seq=lambda: tuple(layers)),
        GetLayerName=layers.get,
        GetNetsByName=dict,
        Tracks=lambda: [_Item("t1"), _Via("v1", _B_MASK), _Item("t2", opening=False)],
        Drawings=lambda: [_Shape("s1"), _Text("x2")],
        Footprints=lambda: [part],
        Zones=tuple,
    )


def _view_closing_in(
    stop: int, fails: bool = False
) -> tuple[list[str], list[MagicMock]]:
    """Make a view whose board closes in native call ``stop``, counted from one.

    That call fails too with ``fails``. Return the calls and the copies KiCad
    parsed. Reading the board after it closed fails the test; using a copy or
    the writer then does not.
    """
    calls: list[str] = []
    late: list[str] = []
    copies: list[MagicMock] = []

    def closed() -> bool:
        return 0 < stop <= len(calls)

    def called(name: str) -> None:
        calls.append(name)
        if fails and closed():
            raise RuntimeError("The board is gone.")

    def read(name: str) -> None:
        if closed():
            # An error here would give way to the guard's, as KiCad's own does.
            late.append(name)
        called(name)

    def guard() -> None:
        if closed():
            raise PermissionError

    def announce(owner: MagicMock, *names: str) -> None:
        for name in names:
            getattr(owner, name).side_effect = lambda *_args, name=name: called(name)

    source = _Native(_open_board(), read)
    # One step reads the footprints, then the zones, so only these are counted.
    source.GetFootprints = tuple

    def get_board() -> _Native:
        read("GetBoard")
        return source

    def parse(*_args: Any) -> MagicMock:
        calls.append("DoLoad")
        copy = MagicMock()
        announce(
            copy,
            "SetLayerName",
            "SetCurrentVariant",
            "SetFileName",
        )
        copy.SetProject.side_effect = lambda *_args: read("SetProject")
        copy.Tracks.return_value = copy.Drawings.return_value = []
        copy.Footprints.return_value = []
        copy.SetEnabledLayers.side_effect = lambda layers: layers.used()
        copy.GetCurrentVariant.side_effect = lambda: (
            calls.append("GetCurrentVariant") or "A"
        )
        copy.BuildConnectivity.side_effect = lambda: (
            calls.append("BuildConnectivity") or True
        )
        copy.SynchronizeProperties.side_effect = lambda: read("project variables")
        copy.GetProperties.side_effect = lambda: calls.append("GetProperties") or {}
        copies.append(copy)
        return copy

    writer = MagicMock()
    announce(writer, "FormatBoardToFormatter", "SetOutputFormatter")
    writer.DoLoad.side_effect = parse
    # It stands for all that KiCad's writer reads of a board or an item.
    writer.Format.side_effect = lambda _source: read("Format")
    pcbnew = SimpleNamespace(
        SEXPR_BOARD_FILE_VERSION=20250000,
        GetMajorMinorVersion=lambda: "10.0",
        PAD=_Pad,
        PCB_VIA=_Via,
        PCB_TRACK=_Track,
        F_Cu=_F_CU,
        F_Mask=_F_MASK,
        F_Paste=_F_PASTE,
        B_Cu=_B_CU,
        B_Mask=_B_MASK,
        B_Paste=_B_PASTE,
        PCB_IO_KICAD_SEXPR=lambda: writer,
        STRING_LINE_READER=MagicMock(),
        STRING_FORMATTER=lambda: SimpleNamespace(GetString=lambda: ""),
    )
    refused = pytest.raises(PermissionError) if stop else nullcontext()
    with refused:
        board_view.SwigBoardView(get_board, pcbnew, "A", guard)
    assert not late, f"read after the board closed in {calls[stop - 1]}"
    return calls, copies


_NATIVE_CALLS = _view_closing_in(0)[0]


@pytest.mark.parametrize("fails", [False, True], ids=["answers", "fails"])
@pytest.mark.parametrize(
    "stop",
    range(1, len(_NATIVE_CALLS) + 1),
    ids=[f"{number}-{name}" for number, name in enumerate(_NATIVE_CALLS, 1)],
)
def test_a_board_closed_while_a_view_is_made_is_not_read_again(
    stop: int, fails: bool
) -> None:
    """Nor is its project, whichever step it closes in; a copy made is released.

    The caller hears its own guard, also when that call fails.
    """
    _calls, copies = _view_closing_in(stop, fails)
    for copy in copies[1:]:  # The first one only gives the writer its layers.
        copy._jlcpcb_release.assert_called_once_with()


def test_a_copys_dimensions_are_drawn_as_the_boards(native: SimpleNamespace) -> None:
    """KiCad works out those that differ again, in the units they had."""
    metric, tight = _Dimension("d2"), _Dimension("d3")
    metric.units, metric.lines = 1, "lines for its variable"
    tight.lines = "lines for its variable"
    native.source.drawings = [_Dimension("d1"), metric, tight]
    native.source.footprints = [_Part("f1", 1, _Pad("p1", ()), _Dimension("d4"))]
    native.source.properties = {"REVISION": "(dimension"}  # They are its content.

    copy = native.backend.board_view("A")._copy()

    part = copy.footprints[0]
    dimensions = [*copy.drawings, *part.GraphicalItems()]
    drawn = {
        item.m_Uuid.AsString(): (item.units, item.updates)
        for item in dimensions
        if item.kind == _Dimension.kind
    }
    assert drawn == {"d1": (0, 1), "d2": (1, 0), "d3": (0, 1), "d4": (0, 1)}


def test_a_copys_dimension_is_drawn_again_for_the_views_variant(
    native: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its text can name the variant, though its lines are as on the board."""
    dimension = _Dimension("d1")
    dimension.units, dimension.lines = 1, "lines for its variable"
    monkeypatch.setattr(_Dimension, "text", "A mm")
    dimension.text = "B mm"  # Another variant is open.
    native.source.drawings = [dimension]
    native.source.properties = {"REVISION": "(dimension"}  # They are its content.
    parse = _Dimension.parsed

    def parsed(source: _Dimension, board: Any) -> Any:
        copied = parse(source, board)
        copied.text = "A mm"
        return copied

    monkeypatch.setattr(_Dimension, "parsed", parsed)
    (copied,) = native.backend.board_view("A")._copy().drawings
    assert (copied.units, copied.updates) == (1, 1)


def test_a_dimension_that_moved_in_the_copy_is_refused(
    native: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody could tell how it is drawn on the board."""
    native.source.drawings = [_Dimension("d1")]
    native.source.properties = {"REVISION": "(dimension"}  # They are its content.
    parse = _Dimension.parsed

    def parsed(source: _Dimension, board: Any) -> Any:
        copied = parse(source, board)
        copied.GetStart = lambda: SimpleNamespace(x=1, y=2)
        return copied

    monkeypatch.setattr(_Dimension, "parsed", parsed)
    with pytest.raises(BackendError, match="does not match it"):
        native.backend.board_view("A")
    assert native.destroyed == [native.clones[0].this]


@pytest.mark.parametrize("replaced", [False, True], ids=["closed", "replaced"])
def test_a_board_gone_while_it_is_copied_gives_no_view(
    native: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, replaced: bool
) -> None:
    """KiCad frees the project the copy has just borrowed, so it is not read."""
    native.source.drawings = [_Dimension("d1")]
    native.source.properties = {"REVISION": "(dimension"}  # They are its content.
    board = type(native.source)
    attach = board.SetProject
    after = board() if replaced else None

    def closing(clone: Any, project: Any, reference_only: bool) -> None:
        attach(clone, project, reference_only)
        native.pcbnew.GetBoard = lambda: after

    freed = MagicMock(side_effect=AssertionError("Read the freed project"))
    monkeypatch.setattr(board, "SetProject", closing)
    monkeypatch.setattr(board, "SynchronizeProperties", freed)
    monkeypatch.setattr(_Dimension, "Update", freed)

    with pytest.raises(BoardChanged):
        native.backend.board_view("A")

    freed.assert_not_called()
    assert native.destroyed == [native.clones[0].this]


def test_a_view_tells_edits_of_the_board_from_edits_of_the_project_text(
    native: SimpleNamespace,
) -> None:
    """Each is compared with what the view was made from, however often it is asked."""
    view = native.backend.board_view("A")
    assert not view.board_changed()
    assert not view.text_variables_changed()

    native.source.properties = {"REVISION": "edited board µΩ"}
    assert view.board_changed()
    assert not view.text_variables_changed()

    native.source.properties = {"REVISION": "saved revision"}
    native.project.variables = {"REVISION": "edited project"}
    assert not view.board_changed()
    assert view.text_variables_changed()
    assert view.text_variables_changed()
    view.close()


def test_a_view_is_not_compared_with_another_board(native: SimpleNamespace) -> None:
    """Even one with the same content: KiCad frees the first board's project."""
    view = native.backend.board_view("A")
    replacement = type(native.source)()
    replacement.properties = dict(native.source.properties)
    native.pcbnew.GetBoard = lambda: replacement
    freed = MagicMock(side_effect=AssertionError("Read the freed project"))
    view._copy().SynchronizeProperties = freed

    for changed in (view.board_changed, view.text_variables_changed):
        with pytest.raises(BoardChanged, match="closed, replaced"):
            changed()
    view.close()


def test_a_copy_kicad_cannot_read_back_is_reported(
    native: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The parser can return nothing rather than fail."""
    monkeypatch.setattr(
        native.pcbnew,
        "PCB_IO_KICAD_SEXPR",
        lambda: SimpleNamespace(DoLoad=lambda *_args: None),
    )
    with pytest.raises(RuntimeError, match="could not read back"):
        native.backend.board_view("A")


@pytest.mark.parametrize("version", ["7.0.11", "8.0.9", "9.0.4"])
def test_a_kicad_without_design_variants_has_no_view(
    native: SimpleNamespace, version: str
) -> None:
    """It is refused before the board is copied."""
    backend = SwigBackend(editor(native.source, version))
    with pytest.raises(RuntimeError, match="no design variants"):
        backend.board_view("")
    assert native.clones == []

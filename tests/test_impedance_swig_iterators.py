"""Verify impedance board readers handle SWIG 4.5 iterators without next()."""

from types import SimpleNamespace
from typing import Any

from impedance.board_copy import copy_for_render
from impedance.pcbnew_adapter import snapshot_board
from impedance.render_context import (
    board_collection_items,
    has_board_collection,
    swig_container_items,
)
from impedance.source_evidence import acquire_source_evidence
from impedance.text_context import resolve_text_context
from tests.test_impedance_board_copy import Board, module
from tests.test_impedance_text_context import Footprint, NativeText


class _Swig45Container:
    """Mimic a SWIG 4.5 KiCad BOARD container whose __iter__ calls removed it.next()."""

    def __init__(self, items: list[Any]) -> None:
        self._items = list(items)

    def __iter__(self) -> Any:
        raise AttributeError("'SwigPyIterator' object has no attribute 'next'")

    def __len__(self) -> int:
        return len(self._items)

    def __getitem__(self, index: int) -> Any:
        return self._items[index]


class _CastWrapper:
    """Mimic a raw BOARD_ITEM returned by container indexing before Cast()."""

    def __init__(self, concrete: Any) -> None:
        self._concrete = concrete

    def Cast(self) -> Any:
        """Return the concrete BOARD_ITEM subclass instance."""
        return self._concrete


class _Swig45Footprint(Footprint):
    """Footprint whose GraphicalItems() returns a SWIG 4.5 DRAWINGS container."""

    serialized = '(footprint "Package_R:R_0402" (layer "F.Cu") (at 0 0))'

    def GraphicalItems(self) -> _Swig45Container:
        """Return a raw DRAWINGS container that fails iteration but supports indexing."""
        return _Swig45Container([_CastWrapper(item) for item in self.graphics])


class _Swig45Board(Board):
    """Board exposing SWIG 4.5 Tracks()/Drawings() whose GetTracks()/GetDrawings() fail."""

    def GetEnabledLayers(self) -> Any:
        """Expose enabled layers for both Seq() and CuStack() callers."""
        return SimpleNamespace(Seq=lambda: self.layers, CuStack=lambda: self.layers)

    def Tracks(self) -> _Swig45Container:
        """Return a raw TRACKS container that fails iteration but supports indexing."""
        return _Swig45Container(
            [_CastWrapper(item) for item in self.items["GetTracks"]]
        )

    def GetTracks(self) -> list[Any]:
        """Mirror KiCad pcbnew.py: list(self.Tracks()) triggers SWIG 4.5 AttributeError."""
        return list(self.Tracks())

    def Drawings(self) -> _Swig45Container:
        """Return a raw DRAWINGS container that fails iteration but supports indexing."""
        return _Swig45Container(
            [_CastWrapper(item) for item in self.items["GetDrawings"]]
        )

    def GetDrawings(self) -> list[Any]:
        """Mirror KiCad pcbnew.py: list(self.Drawings()) triggers SWIG 4.5 AttributeError."""
        return list(self.Drawings())


def test_board_collection_items_uses_indexed_cast_fallback_on_swig45() -> None:
    """board_collection_items and swig_container_items avoid calling it.next()."""
    track = SimpleNamespace(kind="track")
    drawing = SimpleNamespace(kind="drawing")
    graphic = SimpleNamespace(kind="graphic")
    board = _Swig45Board()
    board.items["GetTracks"] = [track]
    board.items["GetDrawings"] = [drawing]
    footprint = _Swig45Footprint((), (graphic,))

    assert has_board_collection(board, "GetTracks")
    assert has_board_collection(board, "GetDrawings")
    assert board_collection_items(board, "GetTracks") == (track,)
    assert board_collection_items(board, "GetDrawings") == (drawing,)
    assert swig_container_items(footprint.GraphicalItems()) == (graphic,)


def test_impedance_board_copy_and_text_context_handle_swig45_containers() -> None:
    """copy_for_render and resolve_text_context work with SWIG 4.5 footprints too."""
    source = _Swig45Board()
    source.items["GetFootprints"] = [
        _Swig45Footprint((NativeText("f", "R1"),), (NativeText("g", "${VERSION}"),))
    ]
    source.items["GetTracks"] = [
        SimpleNamespace(serialized='(segment (start 0 0) (end 1 0) (net "SIG"))')
    ]
    source.items["GetDrawings"] = [
        SimpleNamespace(serialized='(gr_line (start 0 0) (end 1 0) (layer "F.SilkS"))')
    ]
    pcbnew_module = module(source)

    resolved = resolve_text_context(source, pcbnew_module)
    assert {entry.item_id: entry.shown_text for entry in resolved} == {
        "f": "R1",
        "g": "revision B",
    }
    with copy_for_render(source, pcbnew_module) as detached:
        assert len(board_collection_items(detached, "GetTracks")) == 1
        assert len(board_collection_items(detached, "GetDrawings")) == 1
        detached_fp = board_collection_items(detached, "GetFootprints")[0]
        assert len(swig_container_items(detached_fp.GraphicalItems())) == 1


def test_snapshot_board_and_source_evidence_handle_swig45_containers() -> None:
    """snapshot_board and collect_source_evidence avoid SWIG 4.5 GetTracks/GetDrawings."""

    class _FakeTrack:
        def __init__(self) -> None:
            self.m_Uuid = SimpleNamespace(AsString=lambda: "track-uuid-1")

        def GetLayer(self) -> int:
            return 0

        def GetWidth(self) -> int:
            return 200_000

        def GetStart(self) -> Any:
            return SimpleNamespace(x=0, y=0)

        def GetEnd(self) -> Any:
            return SimpleNamespace(x=1_000_000, y=0)

        def GetNetname(self) -> str:
            return "SIG"

    class _FakeDrawing:
        def __init__(self) -> None:
            self.serialized = '(gr_line (start 0 0) (end 1 0) (layer "F.SilkS"))'

    class _FakeFormatter:
        def __init__(self) -> None:
            self._text = ""

        def Format(self, item: Any) -> None:
            self._text = getattr(item, "serialized", str(item))

        def GetStringOutput(self, _clear: bool = True) -> str:
            return self._text

    board = _Swig45Board()
    board.filename = ""
    board.items["GetTracks"] = [_FakeTrack()]
    board.items["GetDrawings"] = [_FakeDrawing()]
    board.GetNetClasses = lambda: {}
    board.GetDesignSettings = lambda: SimpleNamespace(
        GetTrackWidth=lambda: 200_000,
        GetViasDimensionsList=lambda: (),
    )

    pcbnew_module = SimpleNamespace(
        F_Cu=0,
        In1_Cu=4,
        B_Cu=2,
        PCB_IO_KICAD_SEXPR=_FakeFormatter,
        PCB_VIA=type("PCB_VIA", (), {}),
        PCB_ARC=type("PCB_ARC", (), {}),
    )

    snapshot = snapshot_board(board, pcbnew_module)
    assert len(snapshot.traces) == 1
    assert snapshot.traces[0].net == "SIG"

    evidence = acquire_source_evidence(board, pcbnew_module)
    assert evidence.payload

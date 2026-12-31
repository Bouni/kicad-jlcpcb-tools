"""Impedance asks KiCad nothing more of a board that was released while it read it.

KiCad may run code that closes the window, or releases the board, inside
anything it is asked. These tests do so inside each such call in turn, with the
real controls, SWIG backend and snapshot reader over a board double.
"""

from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from kicad_backend.guards import each, guarded
from kicad_backend.swig import SwigBackend
from kicad_backend.swig.board_view import SwigBoardView
from kicad_backend.swig.read import board_identity

from .test_impedance_controls import harness
from .test_impedance_native_pairing import PairBoard
from .test_impedance_render import FakeArc, FakeSerializer, FakeTrack, FakeVia, pcbnew
from .test_impedance_text_context import Footprint, NativeText, Table

__all__ = ["harness"]


class _Reads:
    """List what KiCad is asked, and run something inside one of those reads.

    Reads of one item in a row are one read, as the backend's guard has it.
    """

    def __init__(self) -> None:
        self.start(0, lambda: None)

    def start(self, stop: int, action: Callable[[], None], fails: bool = False) -> None:
        """List from here on, and run ``action`` inside read number ``stop``.

        That read and what follows it raise if ``fails``, as a released board can.
        """
        self.names: list[str] = []
        self._stop, self._action, self._fails = stop, action, fails

    def add(self, name: str) -> None:
        """Note one read."""
        if not self.names or self.names[-1] != name:
            self.names.append(name)
            if len(self.names) == self._stop:
                self._action()
        if self._fails and 0 < self._stop <= len(self.names):
            raise RuntimeError("The board is gone.")

    def each(self, name: str, items: tuple[Any, ...]) -> Iterator[Any]:
        """Give ``items`` as KiCad's containers do, which it asks for each one."""
        for number, item in enumerate(items):
            self.add(f"{name} {number}")
            yield item


def _watched(item: Any, reads: _Reads, name: str, each_getter: bool = False) -> Any:
    """Have ``item`` note what KiCad is asked of it, under ``name``."""
    kind = type(item)

    class Watched(kind):  # type: ignore[misc, valid-type]
        """The double itself, whose native names are noted as they are read."""

        def __getattribute__(self, attribute: str) -> Any:
            value = kind.__getattribute__(self, attribute)
            if attribute[0].isupper() or attribute in _NATIVE_ATTRIBUTES:
                reads.add(f"{name}.{attribute}" if each_getter else name)
            return value

    Watched.__name__ = kind.__name__
    item.__class__ = Watched
    return item


# What KiCad's own names do not start with a capital for, and the text its
# formatter makes of an item.
_NATIVE_ATTRIBUTES = {"this", "m_Uuid", "m_NetSettings", "serialized"}


class _Uncast:
    """What indexing a container gives, which asks the item its class to cast it."""

    def __init__(self, item: Any, name: str, reads: _Reads) -> None:
        self._item, self._name, self._reads = item, name, reads

    def Cast(self) -> Any:
        """Return the item itself."""
        self._reads.add(f"class of {self._name}")
        return self._item


class _Container:
    """One of KiCad's own collections, which it is asked for each item of.

    KiCad casts the items of some as it iterates them, which SWIG 4.5 breaks:
    ``by_index`` has one that can only be indexed.
    """

    def __init__(
        self, name: str, items: tuple[Any, ...], reads: _Reads, by_index: bool = False
    ) -> None:
        self._name, self._items, self._reads = name, items, reads
        self._by_index = by_index

    def __iter__(self) -> Iterator[Any]:
        if self._by_index:
            raise AttributeError("'SwigPyIterator' object has no attribute 'next'")
        return self._reads.each(self._name, self._items)

    def __len__(self) -> int:
        self._reads.add(f"{self._name} size")
        return len(self._items)

    def __getitem__(self, number: int) -> _Uncast:
        name = f"{self._name} {number}"
        self._reads.add(name)
        return _Uncast(self._items[number], name, self._reads)

    def values(self) -> tuple[Any, ...]:
        """Return what a map holds, which KiCad gives in one answer."""
        self._reads.add(f"{self._name} values")
        return self._items


class _Native:
    """Anything KiCad hands out that these tests need only a few getters of."""

    def __init__(self, uuid: str = "", **getters: Any) -> None:
        self.m_Uuid = SimpleNamespace(AsString=lambda: uuid)
        self.serialized = f'(item (uuid "{uuid}"))'
        for name, value in getters.items():
            setattr(self, name, value)


def _pad(uuid: str) -> _Native:
    """Return a rectangular pad on the front."""
    return _Native(
        uuid,
        GetNetname=lambda: "USB_D+",
        GetNumber=lambda: "1",
        FlashLayer=lambda layer: layer == 0,
        GetSize=lambda _layer: SimpleNamespace(x=500_000, y=700_000),
        ShapePos=lambda _layer: SimpleNamespace(x=0, y=0),
        GetShape=lambda _layer: 1,
        GetOrientationDegrees=lambda: 0.0,
    )


def _group(uuid: str, reads: _Reads, parent: Any, kind: int = 1) -> Any:
    """Return a group that ``parent`` holds, as an item in it names it."""
    group = _Native(uuid, GetParentGroup=lambda: parent, Type=lambda: kind)
    group.AsEdaItem = lambda: group
    return _watched(group, reads, f"{uuid} group")


class _Part(Footprint):
    """A footprint with two each of pads, fields, graphics and rule areas."""

    def __init__(self, uuid: str, reads: _Reads, by_index: bool) -> None:
        def children(
            kind: str, make: Callable[[str], Any], by_index: bool = False
        ) -> Callable[[], _Container]:
            """Return a getter of two items, whose own reads are noted too."""
            made = tuple(
                _watched(make(f"{uuid} {kind} {number}"), reads, f"{kind} of {uuid}")
                for number in "ab"
            )
            return lambda: _Container(f"{kind}s of {uuid}", made, reads, by_index)

        self.m_Uuid = SimpleNamespace(AsString=lambda: uuid)
        self.serialized = f'(footprint "{uuid}" (pad "1" smd rect))'
        self.Pads = children("pad", _pad)
        self.GetFields = children(
            "field", lambda name: NativeText(name, "R1", "PCB_FIELD")
        )
        self.GraphicalItems = children(
            "graphic", lambda name: NativeText(name, "4"), by_index
        )
        self.Zones = children("area", _Native)


class _DesignSettings:
    """What a board is set to, its net settings included."""

    def __init__(self, net_settings: Any) -> None:
        self.m_NetSettings = net_settings

    def GetBoardThickness(self) -> int:
        """Return what is read alone where KiCad can't write settings out."""
        return 1_600_000


class _Board(PairBoard):
    """A board with one or more of everything a snapshot is made from."""

    def __init__(
        self, path: str, reads: _Reads, title: str = "", by_index: bool = False
    ) -> None:
        super().__init__()
        names = pcbnew().LayerName

        def items(*made: Any) -> tuple[Any, ...]:
            return tuple(
                _watched(item, reads, f"{title}{type(item).__name__} {number}")
                for number, item in enumerate(made)
            )

        def container(
            kind: str, items: tuple[Any, ...], by_index: bool = False
        ) -> Callable[[], _Container]:
            return lambda: _Container(f"{title}{kind}", items, reads, by_index)

        self.path, self.this, self.reads = path, 101, reads
        self.m_Uuid = SimpleNamespace(AsString=lambda: "board")
        net = "USB_D+"
        vias = [FakeVia(net=net, uuid=uuid) for uuid in ("via", "next via")]
        for via in vias:
            via.FlashLayer = lambda _layer: True
            via.GetPosition = lambda: SimpleNamespace(x=0, y=0)
            via.GetWidth = lambda _layer: 500_000
        tracks = FakeTrack(net=net), *vias, FakeArc(net=net, uuid="arc")
        self.tracks = items(*tracks)
        self.footprints = items(*(_Part(name, reads, by_index) for name in ("1", "2")))
        self.texts = items(NativeText("one", "1"), NativeText("two", "2"))
        cells = items(*(NativeText(uuid, "3", "PCB_TABLECELL") for uuid in "ab"))
        self.table = items(Table(()))[0]
        self.table.GetCells = container("cells", cells)
        self.zones = items(_Native("zone", IsFilled=lambda: True), _Native("other"))
        self.groups = items(_Native("group"), _Native("next"))
        self.Tracks = container("tracks", self.tracks, by_index)
        self.Drawings = container("drawings", (*self.texts, self.table), by_index)
        self.Footprints = container("footprints", self.footprints)
        self.Zones = container("zones", self.zones)
        self.Groups = container("groups", self.groups)
        # Pointers the bindings have no class for.
        self.Generators = container("generators", (object(), object()))
        self.GetNetsByName = container("nets", tuple(self.nets.values()))
        for item in (*self.tracks, *self.texts):
            item.serialized = f'(item "{item.m_Uuid.AsString()}")'
        for item in self.tracks:
            item.GetClass = lambda: "PCB_TRACK"
        for item in (
            *self.tracks,
            *self.texts,
            self.table,
            *self.footprints,
            *self.zones,
            *self.groups,
        ):
            item.GetParentGroup = lambda: None
        outer = _group("outer", reads, None)
        self.tracks[0].GetParentGroup = lambda: _group("inner", reads, outer)
        # The listed generators, found in the last items that can be in one.
        for zone, name in zip(self.zones, ("generator", "next generator")):
            zone.GetParentGroup = lambda name=name: _group(name, reads, None, kind=21)
        layers = _Native(CuStack=lambda: (0, 2), Seq=lambda: (0, 2, 37))
        self.enabled_layers = _watched(layers, reads, f"{title}layer set")
        for number, net in enumerate(self.nets.values()):
            _watched(net, reads, f"{title}net {number}")
        self.design_settings = _watched(
            _DesignSettings(self.settings), reads, f"{title}design settings"
        )
        self.GetStandardLayerName = self.GetLayerName = names
        _watched(self, reads, f"{title}board", each_getter=True)

    def DpCoupledNet(self, native: Any) -> Any:
        self.reads.add(f"partner of {native.name}")
        return super().DpCoupledNet(native)

    def GetFileName(self) -> str:
        return self.path

    def GetVariantNamesForUI(self) -> list[str]:
        return ["< Default >"]

    def GetCopperLayerCount(self) -> int:
        return 2

    def GetEnabledLayers(self) -> Any:
        """Return the board's own set, as KiCad does."""
        return self.enabled_layers

    def GetDesignSettings(self) -> Any:
        return self.design_settings

    def GetTracks(self) -> list[Any]:
        """List them all at once, as KiCad's bindings do for these three."""
        return list(self.Tracks())

    def GetFootprints(self) -> list[Any]:
        return list(self.Footprints())

    def GetDrawings(self) -> list[Any]:
        return list(self.Drawings())

    def GetBoardEdgesBoundingBox(self) -> Any:
        return SimpleNamespace(
            GetX=lambda: 0, GetY=lambda: 0, GetWidth=lambda: 1, GetHeight=lambda: 1
        )

    def GetPageSettings(self) -> str:
        return "page"

    def GetTitleBlock(self) -> str:
        return "title"

    def GetProperties(self) -> str:
        return "properties"

    def GetLayerType(self, _layer: int) -> int:
        return 0


class _SettingsBoard:
    """The empty board whose settings are written out in the open board's place."""

    thisown = False

    def __init__(self, reads: _Reads) -> None:
        self._reads = reads

    def __getattr__(self, name: str) -> Callable[..., None]:
        """Take any setting, and note those that are the open board's own object."""
        assert name.startswith("Set")
        copied = name in {"SetLayerName", "SetLayerType"}
        return lambda *_values: None if copied else self._reads.add(name)


def _editor(reads: _Reads) -> SimpleNamespace:
    """Return a pcbnew module that gives a snapshot everything it asks for."""

    class Formatter(FakeSerializer):
        """Write items, and the settings of a board KiCad loaded from a file."""

        def LoadBoard(self, _path: str, _append: Any) -> Any:
            """Return an empty board."""
            reads.add("LoadBoard")
            return _SettingsBoard(reads)

        def FormatBoardToFormatter(self, _output: Any, _board: Any) -> None:
            """Write a board without settings."""
            reads.add("FormatBoardToFormatter")

    module = pcbnew()
    module.PCB_IO_KICAD_SEXPR = Formatter
    module.STRING_FORMATTER = lambda: SimpleNamespace(GetString=lambda: "(kicad_pcb)")
    module.BOARD = SimpleNamespace(__swig_destroy__=lambda _board: None)
    module.BOARD_ITEM = type("BOARD_ITEM", (), {})
    module.Cast_to_BOARD_ITEM = lambda item: item
    module.PCB_GENERATOR_T = 21
    module.PCB_TABLECELL = NativeText
    module.PAD_SHAPE_RECT = 1
    module.GetMajorMinorVersion = lambda: "10.0"
    return module


class _View(SwigBoardView):
    """The backend's view of a copy the test made."""

    def __init__(self, copy: Any, open_board: Callable[[], Any], module: Any) -> None:
        self.variant = None
        self._clone, self._open_board, self._pcbnew = copy, open_board, module
        self._source_identity = board_identity(open_board())


def _backend(
    path: str, reads: _Reads, of_view: bool, by_index: bool = False
) -> tuple[SwigBackend, Optional[_View], Any]:
    """Return a backend over a board, a view if ``of_view``, and their pcbnew."""
    module = _editor(reads)
    board = _Board(path, reads, by_index=by_index)

    def get_board() -> Any:
        reads.add("GetBoard")
        return board

    module.GetBoard = get_board
    view = None
    if of_view:
        copy = _Board(path, reads, "copy's ", by_index)
        view = _View(copy, get_board, module)
    return SwigBackend(module), view, module


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("of_view", [False, True])
@pytest.mark.parametrize("writes_settings", [False, True])
@pytest.mark.parametrize("by_index", [False, True])
def test_controls_closed_inside_any_read_ask_nothing_more(
    harness: SimpleNamespace,
    by_index: bool,
    writes_settings: bool,
    of_view: bool,
    fails: bool,
) -> None:
    """Neither the open board nor the copy an output is made from is read on.

    The controls say they closed, also when the read they closed in fails.
    """

    def read_closing_at(stop: int) -> tuple[Optional[Exception], list[str]]:
        """Close inside one read; return the refusal and what KiCad was asked."""
        reads = _Reads()
        backend, view, module = _backend(harness.board_path, reads, of_view, by_index)
        harness.parent.pcbnew = module
        controls = harness.integration.ImpedanceControls(
            harness.parent, harness.toolbar, backend
        )
        if not writes_settings:
            del module.STRING_FORMATTER
        reads.start(stop, controls.close, fails)
        try:
            snapshot = controls.snapshot_output(view)
        except harness.integration.SourceSnapshotChanged as error:
            return error, reads.names
        assert snapshot.net_class_error == snapshot.differential_pair_error == ""
        return None, reads.names

    refusal, names = read_closing_at(0)
    assert refusal is None
    for stop in range(1, len(names) + 1):
        refusal, asked = read_closing_at(stop)
        assert refusal is not None, names[stop - 1]
        assert asked == names[:stop]


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("reason", ["SourceSnapshotChanged", "_CaptureSuperseded"])
def test_a_refusal_comes_before_what_the_check_of_the_window_finds(
    harness: SimpleNamespace, reason: str, fails: bool
) -> None:
    """A released board can seem to have no name, or another one."""
    released = False

    def release() -> None:
        nonlocal released
        released = True
        module.GetBoard().path = ""

    def guard() -> None:
        if released:
            raise getattr(harness.integration, reason)("No longer mine")

    for stop in (1, 2):
        reads, released = _Reads(), False
        backend, _view, module = _backend(harness.board_path, reads, False)
        harness.parent.pcbnew = module
        controls = harness.integration.ImpedanceControls(
            harness.parent, harness.toolbar, backend
        )
        controls.check_board(guard)
        reads.start(stop, release, fails)
        with pytest.raises(getattr(harness.integration, reason), match="No longer"):
            controls.check_board(guard)


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("ask", ["check_board", "reload", "_writable_repository"])
def test_controls_closed_while_they_check_their_board_go_no_further(
    harness: SimpleNamespace, ask: str, fails: bool
) -> None:
    """No caller's guard is needed for that, and nothing is written afterwards."""
    for stop in (1, 2):
        reads = _Reads()
        backend, _view, module = _backend(harness.board_path, reads, False)
        harness.parent.pcbnew = module
        controls = harness.integration.ImpedanceControls(
            harness.parent, harness.toolbar, backend
        )
        reads.start(stop, controls.close, fails)
        with pytest.raises(harness.integration.ValidationError, match="is closed"):
            getattr(controls, ask)()
        assert reads.names == ["GetBoard", "board.GetFileName"][:stop]


class _Refused(Exception):
    """What a caller's guard raises once the board it reads is gone."""


@pytest.mark.parametrize("by_index", [False, True])
@pytest.mark.parametrize("of_view", [False, True])
@pytest.mark.parametrize("read", ["info", "layers", "copper_facts"])
def test_a_refusal_comes_before_what_a_released_board_answers(
    read: str, of_view: bool, by_index: bool
) -> None:
    """Its errors become no BackendError, nor a part of the facts."""

    def read_released_at(stop: int) -> tuple[list[int], bool, list[str]]:
        """Release the board inside one read, or before the first.

        Return how much KiCad had been asked at each call of the guard, whether
        its refusal came out, and what KiCad was asked.
        """
        reads = _Reads()
        backend, view, _module = _backend("/board.kicad_pcb", reads, of_view, by_index)
        released = stop == 0
        checks: list[int] = []

        def release() -> None:
            nonlocal released
            released = True

        def guard() -> None:
            checks.append(len(reads.names))
            if released:
                raise _Refused

        output = backend if view is None else view
        reads.start(stop, release, fails=True)
        try:
            if read == "info":
                backend.info(guard)
            elif read == "layers":
                output.layers(guard)
            else:
                output.copper_facts(frozenset(), lambda _arc, _lands: False, guard)
        except _Refused:
            return checks, True, reads.names
        return checks, False, reads.names

    checks, refused, names = read_released_at(-1)
    assert names and not refused
    assert (checks[0], checks[-1]) == (0, len(names))
    for stop in range(len(names) + 1):
        _checks, refused, asked = read_released_at(stop)
        assert refused and asked == names[:stop]


def test_a_collection_is_not_listed_without_a_check() -> None:
    """KiCad can hand out its own container, which it lists only when asked."""
    calls: list[str] = []

    class Container:
        """Note when it is listed."""

        def __iter__(self) -> Iterator[str]:
            calls.append("list")
            return iter(("first", "second"))

    for item in each(Container(), lambda: calls.append("check")):
        calls.append(item)
    assert calls == [
        *("check", "list", "check", "first"),
        *("check", "check", "second", "check"),
    ]


def test_a_guard_is_asked_around_a_read_that_never_asks_it() -> None:
    """A read of one thing needs no check of its own."""
    calls: list[str] = []
    with guarded(lambda: calls.append("guard")):
        calls.append("read")
    assert calls == ["guard", "read", "guard"]

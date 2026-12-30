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

from .impedance_backend_support import open_controls
from .test_impedance_controls import harness
from .test_impedance_native_pairing import PairBoard
from .test_impedance_pad_perimeters import NativePad, NativePolygon
from .test_impedance_render import FakeArc, FakeSerializer, FakeTrack, FakeVia, pcbnew
from .test_impedance_text_context import Footprint, NativeText, Table

__all__ = ["harness"]


class _Reads:
    """List what KiCad is asked, and run something inside one of those reads."""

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


def _watched(item: Any, reads: _Reads, name: str) -> Any:
    """Have ``item`` note what KiCad is asked of it, under ``name``."""
    kind = type(item)

    class Watched(kind):  # type: ignore[misc, valid-type]
        """The double itself, which notes a getter's call and a member's read."""

        def __getattribute__(self, attribute: str) -> Any:
            value = kind.__getattribute__(self, attribute)
            asked = f"{name}.{attribute}"
            if attribute in _NATIVE_MEMBERS:
                reads.add(asked)
                if attribute == "m_Uuid":
                    return _watched(_Uuid(value.AsString()), reads, asked)
            elif attribute[0].isupper() and callable(value):

                def getter(*arguments: Any) -> Any:
                    reads.add(asked)
                    return value(*arguments)

                return getter
            return value

    Watched.__name__ = kind.__name__
    item.__class__ = Watched
    return item


# What the bindings give without a call, and the text the formatter makes of an
# item, which it asks the item for.
_NATIVE_MEMBERS = {"this", "m_Uuid", "m_NetSettings", "serialized"}


class _Uuid:
    """An item's own identifier, which is a part of the item."""

    def __init__(self, text: str) -> None:
        self._text = text

    def AsString(self) -> str:
        """Return the identifier as text."""
        return self._text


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

    KiCad casts the items of some as it iterates them, which SWIG 4.5 breaks
    once the iterator is made: ``by_index`` has one that can only be indexed.
    """

    def __init__(
        self, name: str, items: tuple[Any, ...], reads: _Reads, by_index: bool = False
    ) -> None:
        self._name, self._items, self._reads = name, items, reads
        self._by_index = by_index

    def __iter__(self) -> Iterator[Any]:
        if self._by_index:
            self._reads.add(f"{self._name} iterator")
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


_ROUNDRECT, _CUSTOM = 3, 6
_OUTLINE = (((0, 0), (500_000, 0), (0, 500_000)),)


def _pad(uuid: str, old: bool) -> NativePad:
    """Return a pad on all layers: one with round corners, or of any other shape.

    ``old`` bindings give its orientation only as an angle.
    """
    pad = NativePad(_ROUNDRECT if uuid.endswith("a") else _CUSTOM, (_OUTLINE,))
    pad.m_Uuid = SimpleNamespace(AsString=lambda: uuid)
    pad.GetNumber = lambda: "1"
    pad.FlashLayer = lambda _layer: True
    pad.GetRoundRectCornerRadius = lambda _layer: 250_000
    if old:
        pad.GetOrientationDegrees = None
        pad.GetOrientation = lambda: SimpleNamespace(AsDegrees=lambda: 0.0)
    return pad


class _Arc(FakeArc):
    """An arc that says all KiCad does about one."""

    def GetPosition(self) -> Any:
        """Return its centre."""
        return SimpleNamespace(x=0, y=0)

    def GetRadius(self) -> float:
        """Return its radius."""
        return 100_000.0

    def TransformShapeToPolygon(self, buffer: Any, *_arguments: Any) -> None:
        """Fill in its outline."""
        buffer.polygons = (_OUTLINE,)


def _group(uuid: str, reads: _Reads, parent: Any, kind: int = 1) -> Any:
    """Return a group that ``parent`` holds, as an item in it names it."""
    group = _Native(uuid, GetParentGroup=lambda: parent, Type=lambda: kind)
    group.AsEdaItem = lambda: group
    return _watched(group, reads, f"{uuid} group")


def _zone(uuid: str) -> _Native:
    """Return a zone, or a footprint's rule area."""
    return _Native(uuid, IsFilled=lambda: True, NeedRefill=lambda: False)


class _Part(Footprint):
    """A footprint with two each of pads, fields, graphics and rule areas."""

    def __init__(self, uuid: str, reads: _Reads, old: bool) -> None:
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
        self.Pads = children("pad", lambda name: _pad(name, old))
        self.GetFields = children(
            "field", lambda name: NativeText(name, "R1", "PCB_FIELD")
        )
        self.GraphicalItems = children(
            "graphic", lambda name: NativeText(name, "4"), old
        )
        self.Zones = children("area", _zone)


class _DesignSettings:
    """What a board is set to, its net settings included."""

    def __init__(self, net_settings: Any) -> None:
        self.m_NetSettings = net_settings

    def GetBoardThickness(self) -> int:
        """Return what is read alone where KiCad can't write settings out."""
        return 1_600_000


class _Board(PairBoard):
    """A board with one or more of everything a snapshot is made from.

    ``old`` bindings only let its tracks and drawings be read by index.
    """

    def __init__(
        self, path: str, reads: _Reads, title: str = "", old: bool = False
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

        self.path, self.this = path, 101
        self.m_Uuid = SimpleNamespace(AsString=lambda: "board")
        net = "USB_D+"
        vias = [FakeVia(net=net, uuid=uuid) for uuid in ("via", "next via")]
        for via in vias:
            via.FlashLayer = lambda _layer: True
            via.GetPosition = lambda: SimpleNamespace(x=0, y=0)
            via.GetWidth = lambda _layer: 500_000
        # The arc ends inside the vias, so its outline is read.
        arc = _Arc(net=net, uuid="arc", end=(100_000, 0))
        self.tracks = items(FakeTrack(net=net), *vias, arc)
        self.footprints = items(*(_Part(name, reads, old) for name in ("1", "2")))
        self.texts = items(NativeText("one", "1"), NativeText("two", "2"))
        cells = items(*(NativeText(uuid, "3", "PCB_TABLECELL") for uuid in "ab"))
        table = Table((), "(table)")
        table.GetCells = container("cells", cells)
        # A text the bindings know only as an item, and one that is no text item.
        untyped = _Native("5", GetClass=lambda: "PCB_TEXT", Cast=lambda: self.texts[0])
        other = _Native("6", GetClass=lambda: "PCB_TARGET", GetText=lambda: "6")
        self.drawings = *self.texts, *items(table, untyped, other)
        self.zones = items(_zone("zone"), _zone("next zone"))
        self.groups = items(_Native("group"), _Native("next"))
        self.Tracks = container("tracks", self.tracks, old)
        self.Drawings = container("drawings", self.drawings, old)
        # KiCad gives these in one answer.
        self.GetFootprints = lambda: list(self.footprints)
        self.Zones = lambda: self.zones
        self.Groups = lambda: self.groups
        # Pointers the bindings have no class for.
        self.Generators = lambda: (object(), object())
        nets = _Native(NetsByName=container("nets", tuple(self.nets.values())))
        self.net_info = _watched(nets, reads, f"{title}net list")
        # The bindings ask for the list of nets first.
        self.GetNetInfo = lambda: self.net_info
        self.GetNetsByName = lambda: self.GetNetInfo().NetsByName()
        for item in (*self.tracks, *self.texts):
            item.serialized = f'(item "{item.m_Uuid.AsString()}")'
        for item in self.tracks:
            item.GetClass = lambda: "PCB_TRACK"
        for item in (
            *self.tracks,
            *self.drawings,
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
        _watched(self, reads, f"{title}board")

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
        """List them all at once, as KiCad's bindings do for these two."""
        return list(self.Tracks())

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

    this, thisown = None, False

    def __init__(self, reads: _Reads) -> None:
        self._reads = reads

    @staticmethod
    def __swig_destroy__(_this: Any) -> None:
        """Release the board."""

    def __getattr__(self, name: str) -> Callable[..., None]:
        """Take any setting: some are the open board's own object."""
        if not name.startswith("Set"):
            raise AttributeError(name)
        return lambda *_values: self._reads.add(name)


def _editor(reads: _Reads, old: bool) -> SimpleNamespace:
    """Return a pcbnew module that gives a snapshot everything it asks for.

    ``old`` bindings can't write settings, and have no class for a table's cells.
    """

    class Formatter(FakeSerializer):
        """Write items, and the settings of a board KiCad read from memory."""

        def DoLoad(self, _reader: Any, *_nothing: Any) -> Any:
            """Return an empty board."""
            reads.add("DoLoad")
            return _SettingsBoard(reads)

        def GetStringOutput(self, clear: bool) -> str:
            """Return the item last written."""
            reads.add("GetStringOutput")
            return super().GetStringOutput(clear)

        def FormatBoardToFormatter(self, _output: Any, _board: Any) -> None:
            """Write a board without settings."""
            reads.add("FormatBoardToFormatter")

    def noted(name: str, answer: Callable[..., Any]) -> Callable[..., Any]:
        """Have a function of the module's own noted as well."""
        return lambda *arguments: (reads.add(name), answer(*arguments))[1]

    module = pcbnew()
    module.LayerName = noted("LayerName", module.LayerName)
    module.PCB_IO_KICAD_SEXPR = Formatter
    module.STRING_LINE_READER = lambda content, _name: content
    module.BOARD_ITEM = type("BOARD_ITEM", (), {})
    module.Cast_to_BOARD_ITEM = noted("Cast_to_BOARD_ITEM", lambda item: item)
    module.PCB_GENERATOR_T = 21
    if not old:
        module.PCB_TABLECELL = NativeText
        module.STRING_FORMATTER = lambda: SimpleNamespace(
            GetString=noted("GetString", lambda: "(kicad_pcb)")
        )
    module.PAD_SHAPE_ROUNDRECT = _ROUNDRECT
    module.SHAPE_POLY_SET = NativePolygon
    module.ERROR_INSIDE, module.ERROR_OUTSIDE = "inside", "outside"
    module.GetMajorMinorVersion = lambda: "10.0"
    return module


class _View(SwigBoardView):
    """The backend's view of a copy the test made."""

    def __init__(self, copy: Any, open_board: Callable[[], Any], module: Any) -> None:
        self.variant = None
        self._clone, self._open_board, self._pcbnew = copy, open_board, module
        self._source_identity = board_identity(open_board())


def _backend(
    path: str, reads: _Reads, of_view: bool, old: bool = False
) -> tuple[SwigBackend, Optional[_View], Any]:
    """Return a backend over a board, a view if ``of_view``, and their pcbnew."""
    module = _editor(reads, old)
    board = _Board(path, reads, old=old)

    def get_board() -> Any:
        reads.add("GetBoard")
        return board

    module.GetBoard = get_board
    view = None
    if of_view:
        copy = _Board(path, reads, "copy's ", old)
        view = _View(copy, get_board, module)
    return SwigBackend(module), view, module


def _reads_of_a_check(path: str) -> list[str]:
    """Return what KiCad is asked to say which board is open."""
    reads = _Reads()
    backend, _view, _module = _backend(path, reads, False)
    reads.start(0, lambda: None)
    backend.info()
    return reads.names


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("of_view", [False, True])
@pytest.mark.parametrize("old", [False, True])
def test_controls_closed_inside_any_read_ask_nothing_more(
    harness: SimpleNamespace, old: bool, of_view: bool, fails: bool
) -> None:
    """Neither the open board nor the copy an output is made from is read on.

    The controls say they closed, also when the read they closed in fails.
    """

    def read_closing_at(stop: int) -> tuple[Optional[Exception], list[str]]:
        """Close inside one read; return the refusal and what KiCad was asked."""
        reads = _Reads()
        backend, view, _module = _backend(harness.board_path, reads, of_view, old)
        controls = open_controls(
            harness.integration, harness.parent, harness.toolbar, backend
        )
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

    for stop in range(1, len(_reads_of_a_check(harness.board_path)) + 1):
        reads, released = _Reads(), False
        backend, _view, module = _backend(harness.board_path, reads, False)
        controls = open_controls(
            harness.integration, harness.parent, harness.toolbar, backend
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
    names = _reads_of_a_check(harness.board_path)
    for stop in range(1, len(names) + 1):
        reads = _Reads()
        backend, _view, _module = _backend(harness.board_path, reads, False)
        controls = open_controls(
            harness.integration, harness.parent, harness.toolbar, backend
        )
        reads.start(stop, controls.close, fails)
        with pytest.raises(harness.integration.ValidationError, match="is closed"):
            getattr(controls, ask)()
        assert reads.names == names[:stop]


class _Refused(Exception):
    """What a caller's guard raises once the board it reads is gone."""


@pytest.mark.parametrize("old", [False, True])
@pytest.mark.parametrize("of_view", [False, True])
@pytest.mark.parametrize("read", ["info", "layers", "copper_facts"])
def test_a_refusal_comes_before_what_a_released_board_answers(
    read: str, of_view: bool, old: bool
) -> None:
    """Its errors become no BackendError, nor a part of the facts."""

    def read_released_at(stop: int) -> tuple[list[int], bool, list[str]]:
        """Release the board inside one read, or before the first.

        Return how much KiCad had been asked at each call of the guard, whether
        its refusal came out, and what KiCad was asked.
        """
        reads = _Reads()
        backend, view, _module = _backend("/board.kicad_pcb", reads, of_view, old)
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
                output.copper_facts(frozenset(), lambda _arc, _lands: True, guard)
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

    class Listing:
        """Note each time it is asked for one more."""

        def __init__(self) -> None:
            self._items = iter(("first", "second"))

        def __iter__(self) -> Iterator[str]:
            return self

        def __next__(self) -> str:
            calls.append("next")
            return next(self._items)

    class Container:
        """Note when it is listed."""

        def __iter__(self) -> Iterator[str]:
            calls.append("list")
            return Listing()

    def check(answer: Any = None) -> Any:
        calls.append("check")
        return answer

    for item in each(Container(), check):
        calls.append(item)
    assert calls == [
        *("check", "list", "check"),
        *("next", "check", "first", "check"),
        *("next", "check", "second", "check"),
        *("next", "check"),
    ]


def test_a_guard_is_asked_around_a_read_that_never_asks_it() -> None:
    """A read of one thing needs no check of its own."""
    calls: list[str] = []
    with guarded(lambda: calls.append("guard")):
        calls.append("read")
    assert calls == ["guard", "read", "guard"]

"""Stand-ins for a board KiCad can copy, and for what it copies and plots it with."""

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any, Optional

from kicad_backend.swig.board_items import collection_items

COLLECTIONS = ("GetFootprints", "GetTracks", "GetDrawings", "Zones")
_SETTINGS = {
    "DesignSettings": "1.6 mm",
    "PageSettings": "A3",
    "TitleBlock": "RF prototype",
    "Properties": "REVISION=B",
}


class Item:
    """An item KiCad writes as ``serialized``."""

    def __init__(self, serialized: str, **getters: Any) -> None:
        self.serialized = serialized
        for name, value in getters.items():
            setattr(self, name, lambda *_asked, value=value: value)


def zone(
    *,
    filled: bool = True,
    marked: bool = False,
    copper: bool = True,
    rule_area: bool = False,
) -> Item:
    """Return a zone; KiCad marks one to be filled again after an edit of it."""
    return Item(
        "(zone)",
        IsFilled=filled,
        NeedRefill=marked,
        IsOnCopperLayer=copper,
        GetIsRuleArea=rule_area,
    )


@dataclass
class Net:
    """A net, which is in the Default class until its project says otherwise."""

    name: str
    net_class: str = "Default"

    def GetNetname(self) -> str:
        """Return the net's name; the net of what is on no net has none."""
        return self.name

    def GetNetClassSlow(self) -> str:
        """Return the net's class."""
        return self.net_class

    def SetNetClass(self, value: str) -> None:
        """Put the net in a class."""
        self.net_class = value


class Pointer:
    """The address of a board, and how often KiCad was told to release it."""

    released = 0


class Board:
    """A board with settings, layers, design variants and items."""

    thisown = False

    def __init__(self, **items: Iterable[Any]) -> None:
        self.this = Pointer()
        self.settings = dict(_SETTINGS)
        self.filename = "/project/unsaved-edits.kicad_pcb"
        self.project: Any = "the project"
        self.variants = {"Lite": "Without the radio", "Pro": "Everything"}
        self.variant = "Pro"
        self.connected = True
        self.layers = (0, 4, 2)
        self.layer_names = {0: "Top", 4: "Ground", 2: "Bottom"}
        self.layer_types = {0: 1, 4: 2, 2: 1}
        self.edges = (0, 0, 40, 30)
        self.box = (-5, -5, 60, 50)
        self.items = {name: tuple(items.get(name, ())) for name in COLLECTIONS}
        self.nets = {name: Net(name) for name in ("", "MAINS_L")}

    @staticmethod
    def __swig_destroy__(pointer: Pointer) -> None:
        """Release a board, as KiCad's bindings do for one that Python owns."""
        pointer.released += 1

    def __getattr__(self, name: str) -> Any:
        """Get the items of a kind, or get and set one of the settings."""
        if name in COLLECTIONS:
            return lambda: self.items[name]
        if name[3:] in _SETTINGS and name.startswith("Get"):
            return lambda: self.settings[name[3:]]
        if name[3:] in _SETTINGS and name.startswith("Set"):
            return lambda value: self.settings.update({name[3:]: value})
        raise AttributeError(name)

    def GetFileName(self) -> str:
        """Return the board's file."""
        return self.filename

    def SetFileName(self, name: str) -> None:
        """Name the board's file."""
        self.filename = name

    def GetProject(self) -> Any:
        """Return the project, which is KiCad's own object."""
        return self.project

    def SetProject(self, project: Any, reference_only: bool) -> None:
        """Lend the board another's project."""
        assert reference_only is True
        self.project = project

    def GetNetsByName(self) -> dict[str, Net]:
        """Return the board's own nets."""
        return self.nets

    def FindNet(self, name: str) -> Optional[Net]:
        """Return the net with a name, or None."""
        return self.nets.get(name)

    def GetCurrentVariant(self) -> str:
        """Return the design variant the board shows."""
        return self.variant

    def SetCurrentVariant(self, name: str) -> None:
        """Show a design variant, or Default for one the board lacks."""
        self.variant = name if name in self.variants else ""

    def GetVariantDescription(self, name: str) -> str:
        """Return a design variant's description."""
        return self.variants[name]

    def AddVariant(self, name: str) -> None:
        """Add a design variant."""
        self.variants[name] = ""

    def SetVariantDescription(self, name: str, description: str) -> None:
        """Describe a design variant."""
        self.variants[name] = description

    def BuildConnectivity(self) -> bool:
        """Work out what the board's copper joins."""
        self.joined = self.connected
        return self.connected

    def GetEnabledLayers(self) -> Any:
        """Return the board's own set of layers."""
        return SimpleNamespace(Seq=lambda: self.layers, CuStack=lambda: self.layers)

    def SetEnabledLayers(self, layers: Any) -> None:
        """Copy a set of layers."""
        self.layers = tuple(layers.Seq())

    def GetLayerName(self, layer: int) -> str:
        """Return a layer's name, which users can change."""
        return self.layer_names[layer]

    def SetLayerName(self, layer: int, name: str) -> None:
        """Rename a layer."""
        self.layer_names[layer] = name

    def GetLayerType(self, layer: int) -> int:
        """Return what a layer is for."""
        return self.layer_types[layer]

    def SetLayerType(self, layer: int, kind: int) -> None:
        """Say what a layer is for."""
        self.layer_types[layer] = kind

    def GetBoardEdgesBoundingBox(self) -> Any:
        """Return the box around the board's edges."""
        return _box(self.edges)

    def ComputeBoundingBox(self) -> Any:
        """Return the box around everything on the board."""
        return _box(self.box)


def _box(corners: tuple[int, int, int, int]) -> Any:
    """Return a BOX2I between two corners."""
    left, top, right, bottom = corners
    return SimpleNamespace(
        GetX=lambda: left,
        GetY=lambda: top,
        GetWidth=lambda: right - left,
        GetHeight=lambda: bottom - top,
    )


class PlotOptions:
    """Remember what each of KiCad's plot options was set to last."""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    def __getattr__(self, name: str) -> Any:
        """Return the setter of any option."""
        if not name.startswith("Set"):
            raise AttributeError(name)
        return lambda value: self.values.update({name[3:]: value})


class Controller:
    """Plot a layer as KiCad does: with the options it had when the file was opened."""

    offset = (0, 0)
    mirrored = False
    failure = ""

    def __init__(self, board: Any) -> None:
        self.board = board
        self.options = PlotOptions()
        self.calls: list[str] = []

    def _answer(self, call: str) -> bool:
        """Note a call, and fail it where the test says so."""
        self.calls.append(call)
        if self.failure == f"{call} raises":
            raise RuntimeError(f"{call} failed")
        return self.failure != call

    def GetPlotOptions(self) -> PlotOptions:
        """Return the options of this plot alone."""
        return self.options

    def SetLayer(self, layer: int) -> None:
        """Choose the layer to plot."""
        self.layer = layer

    def OpenPlotfile(self, suffix: str, plot_format: int, _title: str) -> bool:
        """Open the file, with the options as they are."""
        self.opened = dict(self.options.values, Format=plot_format)
        self.path = Path(self.opened["OutputDirectory"], f"board-{suffix}.svg")
        return self._answer("OpenPlotfile")

    def GetPlotter(self) -> Any:
        """Return what draws the file, once it is open."""
        if self.failure == "GetPlotter":
            return None
        x, y = self.offset
        return SimpleNamespace(
            GetPlotOffsetUserUnits=lambda: SimpleNamespace(x=x, y=y),
            GetPlotMirrored=lambda: self.mirrored,
        )

    def PlotLayer(self) -> bool:
        """Draw the layer."""
        colors = self.opened["ColorSettings"]
        self.path.write_text(f"<svg>{self.layer} in {colors}</svg>", encoding="utf-8")
        return self._answer("PlotLayer")

    def GetPlotFileName(self) -> str:
        """Return the file the layer was plotted to."""
        return "missing.svg" if self.failure == "file" else str(self.path)

    def ClosePlot(self) -> None:
        """Finish the file."""
        self._answer("ClosePlot")


def _parts(content: str) -> list[str]:
    """Return the texts of what a board holds, as far as the end of the board."""
    parts, depth, start = [], 0, 0
    for token in re.finditer(r'"[^"]*"|[()]', content):
        if token[0] == "(":
            depth += 1
            start = token.start() if depth == 2 else start
        elif token[0] == ")":
            if depth == 2:
                parts.append(content[start : token.end()])
            depth -= 1
            if not depth:
                return parts
    raise AssertionError("KiCad can crash on a board without an end")


def _read_items(parts: list[str], written: Iterable[Any]) -> tuple[Any, ...]:
    """Return an item for each text of one, in the texts' order."""
    items: dict[str, list[Any]] = {}
    for item in written:
        items.setdefault(item.serialized, []).append(item)
    alike = (items[text] for text in parts if text in items)
    return tuple(same.pop(0) if len(same) > 1 else same[0] for same in alike)


def kicad(source: Any) -> SimpleNamespace:
    """Return a pcbnew module whose editor has ``source`` open.

    It writes items as their ``serialized`` text, and settings as a number for
    the board they were written from. A board read back has the settings and the
    items of ``source`` the text holds, in the text's order. ``parsed`` lists
    those boards, ``plots`` the plots made and ``drops`` the texts KiCad loses.
    """
    formatted: list[Any] = []

    class Writer:
        """KiCad's reader and writer of board files."""

        text: Any = ""

        def DoLoad(self, content: str, *nothing: Any) -> Optional[Board]:
            """Read a board that belongs to no editor and no project."""
            assert nothing == (None, None, None, 0)
            board = Board()
            board.project, board.filename, board.variants = None, "", {}
            board.settings, board.layer_names, board.layer_types = {}, {}, {}
            board.layers = ()
            module.parsed.append(board)
            settings = re.search(r"\(settings (\d+)\)", content)
            if settings is None:
                return board
            written = formatted[int(settings.group(1))]
            for name in ("settings", "variants", "layers", "layer_names"):
                setattr(board, name, getattr(written, name))
            board.layer_types = written.layer_types
            board.edges, board.box = source.edges, source.box
            board.connected = module.connected
            parts = [text for text in _parts(content) if text not in drops]
            for name in COLLECTIONS:
                items = collection_items(module.GetBoard(), name)
                board.items[name] = _read_items(parts, items)
            return board

        def FormatBoardToFormatter(self, output: Any, board: Any) -> None:
            """Write a whole board, changing the fonts it embeds.

            The writer has no output of its own after that.
            """
            assert board in module.parsed, "KiCad changed the editor's board"
            self.text = None
            output.text = f"(kicad_pcb (settings {len(formatted)})\n)\n"
            formatted.append(board)

        def Format(self, item: Any) -> None:
            """Add an item's text."""
            self.text += str(item.serialized) + "\n"

        def GetStringOutput(self, clear: bool) -> str:
            """Return the items' text, and forget it if asked to."""
            text = self.text
            if clear:
                self.text = ""
            return text

    class Output:
        """Text KiCad writes to memory."""

        text = ""

        def GetString(self) -> str:
            """Return the text."""
            return self.text

    def plot(board: Any) -> Controller:
        """Start a plot."""
        module.plots.append(module.Controller(board))
        return module.plots[-1]

    drops: list[str] = []
    module = SimpleNamespace(
        GetBoard=lambda: source,
        GetBuildVersion=lambda: "10.0.4",
        GetMajorMinorVersion=lambda: "10.0",
        GetSettingsManager=lambda: SimpleNamespace(
            GetColorSettings=lambda name: module.themes.get(name)
        ),
        LayerName={0: "F.Cu", 4: "In1.Cu", 2: "B.Cu"}.__getitem__,
        F_Cu=0,
        In1_Cu=4,
        B_Cu=2,
        F_SilkS=5,
        PLOT_FORMAT_SVG=4,
        PLOT_TEXT_MODE_STROKE=2,
        PLOT_CONTROLLER=plot,
        PCB_IO_KICAD_SEXPR=Writer,
        STRING_FORMATTER=Output,
        STRING_LINE_READER=lambda content, _name: content,
        Controller=type("PlannedController", (Controller,), {}),
        connected=True,
        drops=drops,
        parsed=[],
        plots=[],
        themes={"dark": "dark colors"},
    )
    return module

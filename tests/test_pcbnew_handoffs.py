"""No new runtime module is handed KiCad's pcbnew module or its live objects.

Ruff's TID251 rule and test_pcbnew_imports.py stop a module importing pcbnew.
Neither sees its caller pass it the module, a live board or a footprint, as an
argument or through the window, nor an import of the SWIG backend that reads
them. KiCad 11 has none of these, so that code moves behind kicad_backend as
well (#884), and this scan lists the modules still to move.

It goes by name and by annotation, so it can't see a live object passed under
another name, or one more use in a module already listed.
"""

import ast
from pathlib import Path
import re
from typing import Optional

import pytest

from .test_pcbnew_imports import (
    ROOT,
    _import_functions,
    _named_import,
    _runtime_modules,
)

# Where pcbnew and live boards belong.
_BACKEND = "kicad_backend/swig/"
# A parameter or annotated attribute of these names is live, unless its annotation
# names only plain types: the backend's records, or str for a footprint's name.
_LIVE_OBJECTS = ("board", "footprint")
_PLAIN_TYPES = {"BoardSnapshot", "BoardInfo", "ComponentRecord", "str"}
# Whatever its name, one annotated with this has a live board.
_LIVE_TYPE = "BoardView"
# What gives live objects: pcbnew itself, the window's accessors for code still
# to move, fabrication's report board, and the backend's board view, whose board is
# KiCad's until impedance and fabrication read and plot through the view itself.
_LIVE_ACCESSORS = (
    "GetBoard",
    "_legacy_board",
    "_legacy_footprints",
    "get_report_board",
    "board_view",
)
# The modules still handling them, under the step of #884 that moves each one.
_HOLDERS = {
    # Impedance slice 2: copper, freshness and context reads.
    "impedance/pcbnew_adapter.py",
    "impedance/render_context.py",
    "impedance/source_evidence.py",
    "impedance/text_context.py",
    # Impedance slice 3: layer plots and the empty-zone preview.
    "copper_zone_dialog.py",
    "copper_zone_preview.py",
    "impedance/board_copy.py",
    "impedance/board_items.py",
    "impedance/render.py",
    "impedance/service.py",
    # PR 4: fabrication.
    "copper_zones.py",
    "fabrication.py",
    "footprint_helpers.py",
    # Impedance slice 4: what impedance takes from the window.
    "impedance/integration.py",
    # PR 5: DRC, saving, selection, schematic and project lookups.
    "kicad_drc.py",
    "mainwindow.py",
    "schematic_safety.py",
    "schematicexport.py",
    "standalone_impl.py",
    "variant/controller.py",
}


def _holds_live(name: str, annotation: Optional[ast.expr]) -> bool:  # noqa: UP045
    """Return whether a parameter or attribute holds pcbnew or a live object."""
    text = ast.unparse(annotation) if annotation else ""
    types = {word.rpartition(".")[2] for word in re.findall(r"[\w.]+", text)}
    plain = bool(types) and types <= {*_PLAIN_TYPES, "Optional", "None"}
    return (
        "pcbnew" in name or _LIVE_TYPE in types or (name in _LIVE_OBJECTS and not plain)
    )


def _handoff(node: ast.AST, importers: set[str]) -> str:
    """Return the name by which a node takes or gets a live object, or ""."""
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        # The backend's own modules name it without the package: from .swig import x.
        package = getattr(node, "module", None) or ""
        names = [f"{package}.{alias.name}".split(".") for alias in node.names]
        return "swig" if any("swig" in name for name in names) else ""
    loaded = _named_import(node, importers)
    if loaded is not None:
        return "swig" if "swig" in loaded.split(".") else ""
    if isinstance(node, ast.arg):
        return node.arg if _holds_live(node.arg, node.annotation) else ""
    if isinstance(node, ast.AnnAssign):
        name = ast.unparse(node.target).rpartition(".")[2]
        return name if _holds_live(name, node.annotation) else ""
    if isinstance(node, ast.Attribute):
        owner, name = node.value, node.attr
    elif (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in ("getattr", "hasattr", "setattr")
        and len(node.args) > 1
        and isinstance(node.args[1], ast.Constant)
    ):
        owner, name = node.args[0], str(node.args[1].value)
    else:
        return ""
    # Fabrication's live board has the name a snapshot has elsewhere.
    if name == "board" and "fabrication" in ast.unparse(owner):
        return "fabrication.board"
    return name if "pcbnew" in name or name in _LIVE_ACCESSORS else ""


def handoffs(source: str) -> list[str]:
    """Return the places a module is given, or reaches for, pcbnew or a live object.

    That is a parameter or an annotated attribute that holds one, an attribute
    that gets one, by name through ``getattr`` and its siblings too, and an
    import of the SWIG backend.
    """
    tree = ast.parse(source)
    importers = _import_functions(tree)
    found = {
        (node.lineno, name)
        for node in ast.walk(tree)
        if isinstance(node, (ast.arg, ast.expr, ast.stmt))
        and (name := _handoff(node, importers))
    }
    return [f"line {line}: {name}" for line, name in sorted(found)]


def _holders(root: Path = ROOT) -> dict[str, list[str]]:
    """Return the shipped modules outside the SWIG backend with a handoff."""
    return {
        relative: places
        for relative, path in _runtime_modules(root)
        if not relative.startswith(_BACKEND)
        and (places := handoffs(path.read_text(encoding="utf-8")))
    }


def test_no_new_module_is_handed_pcbnew_or_a_live_object() -> None:
    """A new holder fails here; moving one behind the backend shrinks the list."""
    found = _holders()

    new = {module: found[module] for module in found.keys() - _HOLDERS}
    assert new == {}, (
        "Reach the board through kicad_backend instead. Plain data needs another "
        "name or, for a board or footprint, an annotation in _PLAIN_TYPES"
    )
    assert _HOLDERS - found.keys() == set(), "Take these off _HOLDERS"


@pytest.mark.parametrize(
    "source, places",
    [
        ("def f(pcbnew): ...", ["line 1: pcbnew"]),
        ("def f(*, pcbnew_module=None): ...", ["line 1: pcbnew_module"]),
        ("def f(kicad_pcbnew: str): ...", ["line 1: kicad_pcbnew"]),
        ("lambda pcbnew: 0", ["line 1: pcbnew"]),
        ("class A:\n    pcbnew: Any", ["line 2: pcbnew"]),
        ("api = window.pcbnew", ["line 1: pcbnew"]),
        ("api = provider.get_pcbnew()", ["line 1: get_pcbnew"]),
        ("self._pcbnew = api", ["line 1: _pcbnew"]),
        ("self.pcbnew: Any = api", ["line 1: pcbnew"]),
        ('api = getattr(window, "pcbnew", None)', ["line 1: pcbnew"]),
        ("board = api.GetBoard()", ["line 1: GetBoard"]),
        ("read(api.GetBoard)", ["line 1: GetBoard"]),
        ('hasattr(api, "GetBoard")', ["line 1: GetBoard"]),
        ('setattr(window, "pcbnew", api)', ["line 1: pcbnew"]),
        ("board = window._legacy_board()", ["line 1: _legacy_board"]),
        ('getattr(window, "_legacy_board", None)', ["line 1: _legacy_board"]),
        ("window._legacy_footprints(keys)", ["line 1: _legacy_footprints"]),
        ("window.fabrication.board.Zones()", ["line 1: fabrication.board"]),
        ('getattr(fabrication, "board", None)', ["line 1: fabrication.board"]),
        ('getattr(w, "fabrication", None).board', ["line 1: fabrication.board"]),
        ("fabrication.get_report_board()", ["line 1: get_report_board"]),
        ("backend.board_view(name)", ["line 1: board_view"]),
        ("def f(view: BoardView): ...", ["line 1: view"]),
        ('class A:\n    view: Optional["BoardView"]', ["line 2: view"]),
        ("def f(make: Callable[[str], BoardView]): ...", ["line 1: make"]),
        ("def f(board): ...", ["line 1: board"]),
        ("def f(board: Any): ...", ["line 1: board"]),
        ("def f(board: object): ...", ["line 1: board"]),
        ('def f(board: "BOARD"): ...', ["line 1: board"]),
        ("def f(board: Union[BoardSnapshot, Any]): ...", ["line 1: board"]),
        ("def f(footprint: dict[str, Any]): ...", ["line 1: footprint"]),
        ("def f(footprint): ...", ["line 1: footprint"]),
        ("class A:\n    board: Any", ["line 2: board"]),
        ("self.board: Any = live", ["line 1: board"]),
        ("from ..kicad_backend.swig.read import x", ["line 1: swig"]),
        ("from .kicad_backend import swig", ["line 1: swig"]),
        ("from .swig import SwigBackend", ["line 1: swig"]),
        ("from . import swig", ["line 1: swig"]),
        ("import kicad_backend.swig.read", ["line 1: swig"]),
        ('import_module("..kicad_backend.swig", __package__)', ["line 1: swig"]),
        (
            "from importlib import import_module as load\n"
            'load("..kicad_backend.swig", __package__)',
            ["line 2: swig"],
        ),
        ("def f(board: BoardSnapshot): ...", []),
        ('def f(board: "Optional[records.BoardSnapshot]"): ...', []),
        ("self.board: Optional[BoardInfo] = None", []),
        ("self.session.board.components", []),
        ("def f(footprint: str): ...", []),
        ("def f(footprint: ComponentRecord): ...", []),
        ("def f(board_count, get_board): ...", []),
        ("from .kicad_backend import records", []),
        ("from .swigger import x", []),
        ('import_module("wx")', []),
        ("window._read_board()", []),
        ("getattr(window, name)", []),
        ("getattr(*names)", []),
        ('"pcbnew.GetBoard()"', []),
    ],
)
def test_the_scan_finds_handoffs(source: str, places: list[str]) -> None:
    """Pcbnew and live objects count, however reached; records and text do not."""
    assert handoffs(source) == places


def test_only_the_swig_backend_is_left_out(tmp_path: Path) -> None:
    """The scan reads the rest of kicad_backend like any other shipped module."""
    script = Path("PCM", "create_pcm_archive.sh")
    for relative, source in {
        script: (ROOT / script).read_text(encoding="utf-8"),
        "kicad_backend/swig/read.py": "def read(pcbnew): ...\n",
        "kicad_backend/choose.py": "from .swig import SwigBackend\n",
        "tests/doubles.py": "def read(pcbnew): ...\n",
        "view.py": "def show(board): ...\n",
    }.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")

    assert _holders(tmp_path) == {
        "kicad_backend/choose.py": ["line 1: swig"],
        "view.py": ["line 1: board"],
    }

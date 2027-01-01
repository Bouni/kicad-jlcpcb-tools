"""Share compatible native bindings and one owned wx application per test."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import json
import os
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Optional

import pytest

from kicad_backend.swig.detached import own, release

from .native_wx_support import create_native_app
from .wx_harness import load_siblings

# Plotting needs a desktop session; native lanes enable it explicitly.
requires_native_plotting = pytest.mark.skipif(
    os.environ.get("KICAD_JLCPCB_NATIVE_TESTS") != "1",
    reason="native KiCad plotting requires an explicitly enabled desktop session",
)


@pytest.fixture
def native_bindings() -> Iterator[SimpleNamespace]:
    """Reuse one SWIG module per process and release only our application.

    Tests of design variants carry the kicad_variants marker, which skips them
    on a KiCad without the variant API.
    """
    # Scoped test doubles restore this import; keep one set of native wrappers
    # instead of registering another set against the same extension module.
    pcbnew = pytest.importorskip("pcbnew", reason="KiCad pcbnew is unavailable")
    wx = pytest.importorskip("wx", reason="KiCad plotting requires wxPython")
    owns_app = wx.GetApp() is None
    app = create_native_app(wx) if owns_app else wx.GetApp()
    try:
        yield SimpleNamespace(pcbnew=pcbnew, wx=wx, app=app)
    finally:
        if owns_app:
            app.Destroy()


def _native_position(pcbnew: ModuleType, x: float, y: float) -> Any:
    """Create a native point from millimetres."""
    return pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))


def native_field(footprint: Any, name: str) -> Any:
    """Find a footprint field by name the same way on KiCad 9 and 10."""
    return next(
        (field for field in footprint.GetFields() if field.GetName() == name), None
    )


def set_native_field(footprint: Any, name: str, value: str) -> None:
    """Set a footprint field's text through the API the running KiCad has.

    KiCad 7 keeps a footprint's fields in a property map, without visibility.
    """
    if hasattr(footprint, "SetField"):
        footprint.SetField(name, value)
    else:
        footprint.SetProperty(name, value)


def new_native_field_id(pcbnew: ModuleType, footprint: Any) -> int:
    """Return the id the running KiCad gives a field added after the others.

    KiCad 10 gives every user field one kind; KiCad 9 numbers a new field
    with GetNextFieldId() and KiCad 8 with GetFieldCount().
    """
    kind = getattr(pcbnew, "FIELD_T_USER", None)
    if kind is not None:
        return int(kind)
    next_id = getattr(footprint, "GetNextFieldId", None)
    return int(next_id() if callable(next_id) else footprint.GetFieldCount())


def add_native_field(pcbnew: ModuleType, footprint: Any, name: str, text: str) -> None:
    """Add a field after the others, even with a name the footprint holds.

    KiCad 8's footprint dialog and later ones add a field this way; KiCad 7
    has no field objects.
    """
    field = pcbnew.PCB_FIELD(footprint, new_native_field_id(pcbnew, footprint), name)
    field.SetText(text)
    footprint.Add(field)


def native_fields(footprint: Any) -> dict[str, str]:
    """Read every field's text from KiCad 8's fields or KiCad 7's property map."""
    if hasattr(footprint, "GetFields"):
        return {
            str(field.GetName()): str(field.GetText())
            for field in footprint.GetFields()
        }
    return {
        str(name): str(text) for name, text in dict(footprint.GetProperties()).items()
    }


def native_field_text(footprint: Any, name: str) -> Optional[str]:
    """Read a footprint field's text on any KiCad; None when there is no field."""
    return native_fields(footprint).get(name)


def place_native_pad(pad: Any, position: Any) -> None:
    """Put a pad at a position relative to its footprint's origin and rotation.

    KiCad 7 has no SetFPRelativePosition. It stores the relative position as
    Pos0 and recomputes the board position from it when the footprint turns,
    so both are set there.
    """
    if hasattr(pad, "SetFPRelativePosition"):
        pad.SetFPRelativePosition(position)
    else:
        pad.SetPos0(position)
        pad.SetDrawCoord()


def _native_board(
    pcbnew: ModuleType, directory: Path, project_token: str = "PROJECT-TOKEN"
) -> Any:
    """Create base, DNP, and substituted assemblies with visible fabrication text."""
    (directory / "source.kicad_pro").write_text(
        json.dumps(
            {
                "meta": {"version": 1},
                "text_variables": {"EXPORT_TEST": project_token},
            }
        ),
        encoding="utf-8",
    )
    filename = str(directory / "source.kicad_pcb")
    board = pcbnew.NewBoard(filename)
    assert board is not None, "KiCad could not create the native fixture board"
    # KiCad 10.0.6 NewBoard saves the file without setting BOARD::m_fileName.
    # Raw PCB_IO_MGR.Save does not safely translate an empty-path I/O error.
    board.SetFileName(filename)
    board.AddVariant("A")
    board.AddVariant("B")
    board.SetVariantDescription("A", "DNP assembly")
    board.SetLayerName(pcbnew.F_Fab, "JLC_Fab")
    fp = pcbnew.FOOTPRINT(board)
    fp.SetReference("R1")
    fp.SetValue("BASEVALUE")
    fp.SetFPID(pcbnew.LIB_ID("Test", "SOT-23"))
    fp.SetField("LCSC", "C123")
    fp.SetPosition(_native_position(pcbnew, 30, 30))
    for index, field in enumerate((fp.Reference(), fp.Value(), fp.GetField("LCSC"))):
        field.SetLayer(pcbnew.F_Fab)
        field.SetVisible(True)
        field.SetPosition(_native_position(pcbnew, 30, 25 + index * 2))
        field.SetTextSize(_native_position(pcbnew, 1, 1))
        field.SetTextThickness(pcbnew.FromMM(0.15))
    shape = pcbnew.PCB_SHAPE(fp)
    shape.SetShape(pcbnew.SHAPE_T_RECT)
    shape.SetStart(_native_position(pcbnew, 27, 27))
    shape.SetEnd(_native_position(pcbnew, 33, 33))
    shape.SetLayer(pcbnew.F_Fab)
    shape.SetWidth(pcbnew.FromMM(0.1))
    fp.Add(shape)
    board.Add(fp)
    variant = fp.AddVariant("A")
    variant.SetFieldValue("Value", "VARIANTVALUE")
    variant.SetFieldValue("LCSC", "C999")
    variant.SetDNP(True)
    variant = fp.AddVariant("B")
    variant.SetFieldValue("Value", "ROTATED")
    variant.SetFieldValue("LCSC", "C777")
    text = pcbnew.PCB_TEXT(board)
    text.SetText("${VARIANT}; ${VARIANT_DESC}; ${EXPORT_TEST}")
    text.SetPosition(_native_position(pcbnew, 30, 40))
    text.SetLayer(pcbnew.F_Fab)
    text.SetTextSize(_native_position(pcbnew, 1, 1))
    text.SetTextThickness(pcbnew.FromMM(0.15))
    board.Add(text)
    return board


@contextmanager
def loaded_board(pcbnew: ModuleType, path: Path) -> Iterator[Any]:
    """Load a board into no editor and no project, and release it afterwards.

    pcbnew.LoadBoard() makes the board's project the only one KiCad has open.
    """
    board = pcbnew.PCB_IO_KICAD_SEXPR().LoadBoard(str(path), None)
    assert board is not None, f"KiCad could not load {path.name}"
    own(board)
    try:
        yield board
    finally:
        release(board)


class Editor:
    """A pcbnew module whose editor has ``board`` open, for a board no editor holds."""

    def __init__(self, pcbnew: Any, board: Any) -> None:
        self._pcbnew = pcbnew
        self.board = board

    def GetBoard(self) -> Any:  # noqa: N802
        """Return the open board."""
        return self.board

    def __getattr__(self, name: str) -> Any:
        """Reach every other pcbnew function."""
        return getattr(self._pcbnew, name)


def editor_backend(swig: ModuleType, pcbnew: Any, board: Any) -> Any:
    """Open the SWIG backend on ``board``, as if the editor had it open."""
    return swig.SwigBackend(Editor(pcbnew, board), lock=swig.BoardLock())


VARIANT_SESSION_MODULES = (
    "kicad_backend",
    "kicad_backend.swig",
    "app.session",
    "app.variants",
    "variant.assembly",
    "variant.store",
)


def variant_session(
    load: Callable[[str], ModuleType],
    pcbnew: Any,
    board: Any,
    parent: Any,
    project_path: str,
) -> Any:
    """Open the variant matrix's session on ``board``, as the main window opens it.

    ``load`` returns each of ``VARIANT_SESSION_MODULES`` by name. The board
    is read through the SWIG backend as if the editor had it open.
    """
    backend = editor_backend(load("kicad_backend.swig"), pcbnew, board)
    plugin = load("app.session").PluginSession(
        backend, SimpleNamespace(), SimpleNamespace()
    )
    plugin.check_board()
    return plugin.open_variants(
        load("variant.store").VariantStore(parent, project_path, backend)
    )


@pytest.fixture
def native_runtime(
    native_bindings: SimpleNamespace, tmp_path: Path
) -> Iterator[SimpleNamespace]:
    """Load production export objects around a disposable native variant project."""
    with load_siblings(
        "_variant_fabrication_native_test",
        (
            "fabrication",
            *VARIANT_SESSION_MODULES,
            "correction_data",
            "core.settings_persistence",
        ),
        {},
    ) as modules:
        pcbnew = native_bindings.pcbnew
        board = _native_board(pcbnew, tmp_path)
        source = tmp_path / "source.kicad_pcb"
        assert str(board.GetFileName()) == str(source), (
            "The native fixture board must retain its explicit saved filename"
        )
        pcbnew.PCB_IO_MGR.Save(pcbnew.PCB_IO_MGR.KICAD_SEXP, str(source), board)
        parent = SimpleNamespace(settings={})

        def save_settings(variant_patch: Any = None) -> None:
            saved = modules["core.settings_persistence"].save_settings_document(
                tmp_path, parent.settings, variant_patch
            )
            parent.settings.clear()
            parent.settings.update(saved)

        parent.save_settings = save_settings
        session = variant_session(
            modules.__getitem__, pcbnew, board, parent, str(tmp_path)
        )

        def read(other: Any, board_id: str) -> Any:
            """Read another board as the matrix interprets it."""
            backend = modules["kicad_backend.swig"].SwigBackend(Editor(pcbnew, other))
            return modules["variant.assembly"].assembly_snapshot(
                backend.snapshot(), board_id
            )

        yield SimpleNamespace(
            pcbnew=pcbnew,
            board=board,
            session=session,
            read=read,
            fabrication=modules["fabrication"],
            correction_data=modules["correction_data"],
        )

"""CLI board ownership, silkscreen checks and isolated DRC inputs."""

from pathlib import Path
import shutil
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from kicad_backend import BackendError
from kicad_backend.swig import SwigBackend
from tests.native_kicad_support import native_bindings, requires_native_plotting
from tests.test_golden_outputs import fixture_board
from tests.wx_harness import load_siblings, module

__all__ = ["native_bindings"]


@pytest.mark.parametrize("load_failure", [False, True])
def test_saved_board_scopes_native_ownership(
    tmp_path: Path, load_failure: bool
) -> None:
    """No native call can accidentally operate on an editor board."""
    path = tmp_path / "board.kicad_pcb"
    path.touch()
    saved = SimpleNamespace(GetFileName=lambda: str(path))
    editor = object()
    pcbnew = module(
        "pcbnew",
        ActionPlugin=object,
        GetMajorMinorVersion=lambda: "9.0",
        GetBoard=lambda: editor,
        LoadBoard=MagicMock(return_value=None if load_failure else saved),
    )
    wx = module(
        "wx",
        GetApp=lambda: None,
        App=MagicMock(),
        Log=MagicMock(),
        LogStderr=MagicMock(),
    )
    with load_siblings(
        "_cli_backend_test", ("plugin",), {"pcbnew": pcbnew, "wx": wx}
    ) as modules:
        plugin = modules["plugin"]
        if load_failure:
            with (
                pytest.raises(RuntimeError, match="could not load"),
                plugin.open_board(path),
            ):
                pytest.fail("An unreadable board must stop generation")
        else:
            with (
                pytest.raises(ValueError, match="export failed"),
                plugin.open_board(path) as backend,
            ):
                assert backend.info().file_name == str(path)
                assert backend._board() is saved
                assert pcbnew.GetBoard() is editor
                raise ValueError("export failed")
            with pytest.raises(RuntimeError, match="no longer has an open board"):
                backend.info()
    pcbnew.LoadBoard.assert_called_once_with(str(path.resolve()))
    wx.App.assert_called_once_with(False)
    wx.Log.SetActiveTarget.assert_called_once_with(wx.LogStderr.return_value)
    wx.App.return_value.Destroy.assert_called_once_with()


def test_empty_drc_save_is_a_failure_and_never_overwrites(tmp_path: Path) -> None:
    """The raw writer has no return code, so a missing result must be detected."""
    manager = MagicMock()
    api = SimpleNamespace(
        GetMajorMinorVersion=lambda: "9.0", GetBoard=object, PCB_IO_MGR=manager
    )
    backend = SwigBackend(api)
    path = tmp_path / "copy.kicad_pcb"
    with pytest.raises(BackendError, match="could not write"):
        backend.save_prepared_board(path)
    path.write_bytes(b"original")
    with pytest.raises(FileExistsError):
        backend.save_prepared_board(path)
    manager.Save.assert_called_once()
    assert path.read_bytes() == b"original"


def test_count_only_order_marks_on_silkscreen() -> None:
    """Include both faces, every supported barcode and both serial orientations."""

    class Shape(SimpleNamespace):
        """A KiCad filled rectangle or outline."""

    class Text(SimpleNamespace):
        """A KiCad text drawing."""

    def rect(width: int, height: int, *, solid: bool = True) -> Shape:
        return Shape(
            IsOnLayer=lambda layer: layer == "back",
            GetCenter=lambda: SimpleNamespace(x=0, y=0),
            IsSolidFill=lambda: solid,
            GetShape=lambda: "rect",
            GetRectCorners=lambda: [
                SimpleNamespace(x=width, y=height),
                SimpleNamespace(x=0, y=0),
            ],
        )

    def text(value: str, side: str) -> Text:
        return Text(
            IsOnLayer=lambda layer: layer == side,
            GetCenter=lambda: SimpleNamespace(x=0, y=0),
            GetText=lambda: value,
        )

    drawings = [
        text(" JLCJLCJLCJLC ", "front"),
        text("JLCJLCJLCJLC", "copper"),
        text("JLC", "front"),
        rect(5, 5),
        rect(8, 8),
        rect(10, 10),
        rect(10, 2),
        rect(2, 10),
        rect(5, 5, solid=False),
        rect(6, 6),
    ]
    api = SimpleNamespace(
        GetMajorMinorVersion=lambda: "8.0",
        GetBoard=lambda: SimpleNamespace(Drawings=lambda: drawings),
        F_SilkS="front",
        B_SilkS="back",
        S_RECT="rect",
        PCB_TEXT=Text,
        PCB_SHAPE=Shape,
        ToMM=float,
    )
    assert SwigBackend(api).count_order_number_placeholders() == 6


@pytest.mark.native_kicad
@requires_native_plotting
def test_native_prepared_copy_keeps_fills_and_source_identity(
    native_bindings: SimpleNamespace, tmp_path: Path
) -> None:
    """Refill a saved board and send that copper to DRC without saving the original."""
    source = fixture_board("two_layer", native_bindings.pcbnew)
    board = Path(shutil.copyfile(source, tmp_path / "source.kicad_pcb"))
    original = board.read_bytes()
    assert b"(filled_polygon" not in original
    copy = tmp_path / "checks" / board.name
    copy.parent.mkdir()
    with (
        load_siblings("_cli_backend_native", ("plugin",), {}) as modules,
        modules["plugin"].open_board(board) as backend,
    ):
        before = backend.info()
        assert backend.count_order_number_placeholders() == 1
        backend.refill_zones()
        backend.save_prepared_board(copy)
        assert backend.info() == before
    assert native_bindings.wx.GetApp() is native_bindings.app
    assert b"(filled_polygon" in copy.read_bytes()
    assert board.read_bytes() == original

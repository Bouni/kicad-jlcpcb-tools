"""Standalone mode opens the window on a demo board, without KiCad."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from .native_window_support import window_ui
from .native_wx_support import run_native, wait_until
from .wx_harness import load_siblings, module, wx_stubs

__all__ = ["window_ui"]


def _demo_parts(entry: Any, folder: Path) -> list[dict[str, Any]]:
    """List the demo board's parts as the window's store reads them."""
    backend = entry["__main__"].demo_backend(folder)
    parent = SimpleNamespace(
        settings={}, _read_board=backend.snapshot, _held_board=backend.snapshot
    )
    return entry["store"].Store(parent, str(folder)).read_all()


def test_the_demo_board_has_a_part_to_list(tmp_path: Path) -> None:
    """The window asks for a saved board, and its list would be empty without one."""
    package = "_standalone_mode_tests"
    window = module(f"{package}.mainwindow", JLCPCBTools=None)
    stubs = {**wx_stubs(), window.__name__: window}
    with load_siblings(package, ("__main__", "store"), stubs) as entry:
        (row,) = _demo_parts(entry, tmp_path)
        board = Path(entry["__main__"].demo_backend(tmp_path).info().file_name)

    assert (row["reference"], row["value"], row["lcsc"]) == ("R1", "100", "")
    assert board.is_file() and board.parent == tmp_path


@pytest.mark.native_wx
def test_the_window_opens_on_the_demo_board(window_ui: Any, tmp_path: Path) -> None:
    """The real window lists the part with no pcbnew behind it."""
    folder = tmp_path / "demo"
    folder.mkdir()

    def check(host: Any, wx: Any) -> None:
        backend = window_ui.standalone.demo_backend(folder)
        frame = window_ui.mainwindow.JLCPCBTools(host, backend)
        try:
            frame.Show()
            model = frame.partlist_data_model
            assert [row[model.columns["REF_COL"]] for row in model.data] == ["R1"]
        finally:
            frame.Close()
            wait_until(wx, lambda: not frame)

    run_native(check)

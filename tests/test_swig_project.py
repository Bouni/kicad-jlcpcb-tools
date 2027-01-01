"""How the SWIG backend names the project KiCad has loaded for the board."""

from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from .swig_doubles import Board, editor
from .wx_harness import load_siblings


@pytest.fixture
def name_of(tmp_path: Path) -> Iterator[Callable[..., Any]]:
    """Ask for the project of a board, in a folder with these project files."""
    with load_siblings("_swig_project_tests", ("kicad_backend.swig",), {}) as loaded:

        def ask(project: object, loaded_projects: dict[str, object]) -> Any:
            for name in loaded_projects:
                (tmp_path / name).write_text("{}", encoding="utf-8")
            board = Board([])
            board.GetFileName = lambda: str(tmp_path / "renamed.kicad_pcb")
            board.GetProject = lambda: project
            pcbnew = editor(board)
            pcbnew.GetSettingsManager = lambda: SimpleNamespace(
                GetProject=lambda path: loaded_projects.get(Path(path).name)
            )
            return loaded["kicad_backend.swig"].SwigBackend(pcbnew).project_name()

        yield ask


def test_a_board_saved_under_another_name_keeps_its_project(
    name_of: Callable[..., Any],
) -> None:
    """KiCad opens and locks the schematic of the project it loaded."""
    project = object()

    assert name_of(project, {"real.kicad_pro": project, "other.kicad_pro": None}) == (
        "real"
    )


@pytest.mark.parametrize("matches", [0, 2])
def test_a_project_that_is_not_one_of_the_folders_files_has_no_name(
    name_of: Callable[..., Any], matches: int
) -> None:
    """Callers then go by the board's name."""
    project = object()
    found = [project] * matches + [None] * (2 - matches)

    assert name_of(project, dict(zip(("a.kicad_pro", "b.kicad_pro"), found))) is None


def test_a_board_without_a_project_has_no_name(name_of: Callable[..., Any]) -> None:
    """KiCad has none loaded for the files beside it either."""
    assert name_of(None, {"renamed.kicad_pro": None}) is None


def test_no_open_board_has_no_project_name() -> None:
    """The window still asks while it closes, and then finds no schematic to save."""
    with load_siblings("_swig_project_tests", ("kicad_backend.swig",), {}) as loaded:
        backend = loaded["kicad_backend.swig"].SwigBackend(editor(None))

        assert backend.project_name() is None

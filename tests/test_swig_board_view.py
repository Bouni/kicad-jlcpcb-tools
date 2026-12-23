"""The SWIG backend's view of a design variant, over stand-ins for KiCad's objects."""

from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from kicad_backend import BoardChanged
from kicad_backend.swig import SwigBackend, board_view

from .swig_doubles import editor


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

        def SynchronizeProperties(self) -> None:
            if state.failure == "properties":
                raise RuntimeError("properties unavailable")
            self.properties = dict(self.project.variables)

        def GetProperties(self) -> dict[str, str]:
            return self.properties

    source = Board()
    source.this = 0
    Path(source.filename).write_bytes(b"original PCB bytes")
    monkeypatch.setattr(
        board_view,
        "_board_content",
        lambda board, _pcbnew: json.dumps(board.properties),
    )

    class IO:
        def DoLoad(self, document: str, *_args: Any) -> Any:
            clone = Board()
            clone.properties = json.loads(document)
            clone.project = None
            clone.filename = ""
            state.clones.append(clone)
            return clone

    pcbnew = editor(source)
    pcbnew.PCB_IO_KICAD_SEXPR = IO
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
    clone = view.board
    assert clone.GetCurrentVariant() == name
    assert clone.GetFileName() == native.source.GetFileName()
    assert clone.GetProject() is native.project
    assert clone.GetProperties() == native.project.variables
    assert not clone.thisown
    assert native.source.__dict__ == source_before
    assert native.project.__dict__ == project_before
    assert Path(native.source.filename).read_bytes() == b"original PCB bytes"
    view.close()
    view.close()
    assert native.destroyed == [clone.this]
    assert not clone._jlcpcb_release.alive
    with pytest.raises(RuntimeError, match="closed"):
        _ = view.board


@pytest.mark.parametrize("failure", ["variant", "project", "properties"])
def test_a_view_that_cannot_be_made_releases_its_copy(
    native: SimpleNamespace, failure: str
) -> None:
    """At once, although the failure's traceback still refers to the copy."""
    native.failure = failure
    with pytest.raises(RuntimeError) as caught:
        native.backend.board_view("A")
    assert caught.value.__traceback__ is not None
    assert native.destroyed == [native.clones[0].this]
    assert not native.clones[0]._jlcpcb_release.alive
    assert native.source.variant == "B"
    assert native.project.settings == "source"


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
    view.board.SynchronizeProperties = freed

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

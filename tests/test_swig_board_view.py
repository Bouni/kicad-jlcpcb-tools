"""The SWIG backend's view of a design variant, over stand-ins for KiCad's objects."""

from collections.abc import Callable
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from kicad_backend import BackendError, BoardChanged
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

        def BuildConnectivity(self) -> bool:
            return state.failure != "connectivity"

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
        lambda board, *_args: json.dumps(board.properties),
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


@pytest.mark.parametrize(
    "failure", ["variant", "connectivity", "project", "properties"]
)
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


def test_a_copys_text_is_broken_only_between_its_items() -> None:
    """KiCad's reader takes a line of limited length, and text as it stands."""
    parsed: list[str] = []
    pcbnew = SimpleNamespace(
        STRING_LINE_READER=lambda content, _name: parsed.append(content),
        PCB_IO_KICAD_SEXPR=lambda: SimpleNamespace(DoLoad=lambda *_args: MagicMock()),
    )
    content = '(a "1)(2 \\")(\\\\")(b "\\\\")(c)(d ")("(e)(f))'
    board_view._parse_board(content, "copy", pcbnew)
    assert parsed == ['(a "1)(2 \\")(\\\\")\n(b "\\\\")\n(c)\n(d ")("(e)\n(f))']


def test_a_board_with_too_long_an_item_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """KiCad would abort rather than fail, so it is not asked to read the copy."""
    monkeypatch.setattr(board_view, "_LINE_LIMIT", 20)
    pcbnew = MagicMock()
    # KiCad counts bytes and the line's end, 19 of them here and then 20.
    board_view._parse_board('(a "' + "µ" * 6 + '")\n(b)', "copy", pcbnew)
    pcbnew.reset_mock()
    with pytest.raises(BackendError, match="too long"):
        board_view._parse_board('(a "x' + "µ" * 6 + '")\n(b)', "copy", pcbnew)
    assert pcbnew.mock_calls == []


_BOARD_READS = frozenset(
    {
        "this",
        "m_Uuid",
        "GetFileName",
        "GetProject",
        "GetCopperLayerCount",
        "GetEnabledLayers",
        "GetLayerName",
        "Format",
    }
)


class _Source:
    """An open board whose every read is announced before it is answered."""

    def __init__(self, on_read: Callable[[str], None]) -> None:
        self.on_read = on_read
        self.this = 7
        self.m_Uuid = SimpleNamespace(AsString=lambda: "board-uuid")

    def __getattribute__(self, name: str) -> Any:
        if name in _BOARD_READS:
            object.__getattribute__(self, "on_read")(name)
        return object.__getattribute__(self, name)

    def GetFileName(self) -> str:
        return "board.kicad_pcb"

    def GetProject(self) -> object:
        return SimpleNamespace()

    def GetCopperLayerCount(self) -> int:
        return 2

    def GetEnabledLayers(self) -> SimpleNamespace:
        """Return the board's own set, as KiCad does, so using it reads the board."""
        on_read = self.on_read
        return SimpleNamespace(
            read=lambda: on_read("enabled layers"),
            Seq=lambda: on_read("Seq") or [0, 2],
        )

    def GetLayerName(self, layer: int) -> str:
        return f"layer {layer}"

    def Format(self) -> None:
        """Stand for all that KiCad's writer reads."""


def _view_closing_in(stop: int) -> tuple[list[str], list[MagicMock]]:
    """Make a view whose board closes in native call ``stop``, counted from one.

    Return the calls and the copies KiCad parsed. Reading the board after it
    closed fails the test; using a copy or the writer then does not.
    """
    calls: list[str] = []
    copies: list[MagicMock] = []

    def closed() -> bool:
        return 0 < stop <= len(calls)

    def read(name: str) -> None:
        assert not closed(), f"{name} after the board closed in {calls[stop - 1]}"
        calls.append(name)

    def guard() -> None:
        if closed():
            raise PermissionError

    def announce(owner: MagicMock, *names: str) -> None:
        for name in names:
            getattr(owner, name).side_effect = lambda *_args, name=name: calls.append(
                name
            )

    source = _Source(read)

    def get_board() -> _Source:
        read("GetBoard")
        return source

    def parse(*_args: Any) -> MagicMock:
        calls.append("DoLoad")
        copy = MagicMock()
        announce(
            copy,
            "SetCopperLayerCount",
            "SetLayerName",
            "SetCurrentVariant",
            "SetFileName",
        )
        copy.SetProject.side_effect = lambda *_args: read("SetProject")
        copy.SetEnabledLayers.side_effect = lambda layers: layers.read()
        copy.GetCurrentVariant.side_effect = lambda: (
            calls.append("GetCurrentVariant") or "A"
        )
        copy.BuildConnectivity.side_effect = lambda: (
            calls.append("BuildConnectivity") or True
        )
        copy.SynchronizeProperties.side_effect = lambda: read("project variables")
        copy.GetProperties.side_effect = lambda: calls.append("GetProperties") or {}
        copies.append(copy)
        return copy

    writer = MagicMock()
    announce(writer, "FormatBoardToFormatter", "SetOutputFormatter")
    writer.DoLoad.side_effect = parse
    writer.Format.side_effect = lambda board: board.Format()
    pcbnew = SimpleNamespace(
        SEXPR_BOARD_FILE_VERSION=20250000,
        GetMajorMinorVersion=lambda: "10.0",
        PCB_IO_KICAD_SEXPR=lambda: writer,
        STRING_LINE_READER=MagicMock(),
        STRING_FORMATTER=lambda: SimpleNamespace(GetString=lambda: ""),
    )
    if stop:
        with pytest.raises(PermissionError):
            board_view.SwigBoardView(get_board, pcbnew, "A", guard)
    else:
        board_view.SwigBoardView(get_board, pcbnew, "A", guard)
    return calls, copies


_NATIVE_CALLS = _view_closing_in(0)[0]


@pytest.mark.parametrize(
    "stop",
    range(1, len(_NATIVE_CALLS) + 1),
    ids=[f"{number}-{name}" for number, name in enumerate(_NATIVE_CALLS, 1)],
)
def test_a_board_closed_while_a_view_is_made_is_not_read_again(stop: int) -> None:
    """Nor is its project, whichever call it closes in; a copy made is released."""
    _calls, copies = _view_closing_in(stop)
    for copy in copies[1:]:  # The first one only gives the writer its layers.
        copy._jlcpcb_release.assert_called_once_with()


@pytest.mark.parametrize("replaced", [False, True], ids=["closed", "replaced"])
def test_a_board_gone_while_it_is_copied_gives_no_view(
    native: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, replaced: bool
) -> None:
    """KiCad frees the project the copy has just borrowed, so it is not read."""
    board = type(native.source)
    attach = board.SetProject
    after = board() if replaced else None

    def closing(clone: Any, project: Any, reference_only: bool) -> None:
        attach(clone, project, reference_only)
        native.pcbnew.GetBoard = lambda: after

    freed = MagicMock(side_effect=AssertionError("Read the freed project"))
    monkeypatch.setattr(board, "SetProject", closing)
    monkeypatch.setattr(board, "SynchronizeProperties", freed)

    with pytest.raises(BoardChanged):
        native.backend.board_view("A")

    freed.assert_not_called()
    assert native.destroyed == [native.clones[0].this]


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

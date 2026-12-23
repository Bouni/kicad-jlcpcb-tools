"""Check the copies that show a design variant, in disposable KiCad processes."""

import gc
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import weakref

import pytest

from tests.native_kicad_support import (
    _native_board,
    native_bindings,
    native_runtime,
    requires_native_plotting,
)
from tests.native_wx_support import isolated_native

pytestmark = [
    pytest.mark.native_kicad,
    pytest.mark.kicad_variants,
    requires_native_plotting,
]

__all__ = ["native_bindings", "native_runtime"]


def _properties(board: Any) -> dict[str, str]:
    """Compare text values independently of KiCad's native wxString key hashes."""
    return {str(key): str(value) for key, value in dict(board.GetProperties()).items()}


def test_native_plot_board_is_released_once_and_leaves_the_open_board_alone(
    request: pytest.FixtureRequest,
) -> None:
    """Each generation plots from a copy of its own, unsaved edits included."""
    if os.environ.get("KICAD_PLOT_IO_CHILD") != "1":
        pytest.importorskip("pcbnew", reason="KiCad pcbnew is unavailable")
    if isolated_native(request, "KICAD_PLOT_IO_CHILD", native="kicad"):
        return

    runtime = request.getfixturevalue("native_runtime")
    board, session = runtime.board, runtime.session
    board.SetCurrentVariant("B")
    project_id = int(board.GetProject())
    properties = _properties(board)
    source = Path(board.GetFileName())
    saved = source.read_bytes()
    project_path = source.with_suffix(".kicad_pro")
    saved_project = project_path.read_bytes()
    text = next(item for item in board.Drawings() if hasattr(item, "GetText"))
    text.SetText("Unsaved text: ${EXPORT_TEST}")
    exporter = runtime.fabrication.Fabrication(SimpleNamespace(settings={}), board)
    session.set_output_variant("A")
    for _ in range(20):
        snapshot, name = session.begin_generation()
        exporter.begin_generation(snapshot, name, (), session.validate_generation)
        staging = Path(exporter._generation.directory.name)
        try:
            clone = exporter._get_plot_board()
            assert int(clone.this) != int(board.this)
            release = clone._jlcpcb_release
            assert release.alive, "The detached plot board must have an owner"
            exporter._own_board_copy(clone)
            assert clone._jlcpcb_release is release
            assert str(clone.GetCurrentVariant()) == "A"
            assert _properties(clone)["EXPORT_TEST"] == "PROJECT-TOKEN"
            assert any(
                str(item.GetText()) == "Unsaved text: ${EXPORT_TEST}"
                for item in clone.Drawings()
                if hasattr(item, "GetText")
            )
            reference = weakref.ref(clone)
            del clone
        finally:
            exporter.abort_generation()
            session.end_generation()
        gc.collect()
        assert reference() is None, "Generation cleanup retained its plot board"
        assert not release.alive, "Generation cleanup did not release its board"
        assert not staging.exists()
        assert str(board.GetCurrentVariant()) == "B"
        assert int(board.GetProject()) == project_id
        assert _properties(board) == properties
        assert source.read_bytes() == saved
        assert project_path.read_bytes() == saved_project
        session.refresh()


@pytest.mark.parametrize("start", ["cold", "warm", "reopened"])
def test_native_project_variables_remain_separate(
    request: pytest.FixtureRequest, tmp_path: Path, start: str
) -> None:
    """Actual project files supply distinct values through save/reopen and copies."""
    if isolated_native(request, "KICAD_PROJECT_COPY_CHILD", native="kicad"):
        return
    bindings = request.getfixturevalue("native_bindings")
    pcbnew = bindings.pcbnew
    if start == "warm":
        default = pcbnew.BOARD()
        assert default is not None
    runtime = request.getfixturevalue("native_runtime")
    second_path = tmp_path / "second"
    second_path.mkdir()
    second = _native_board(pcbnew, second_path, "SECOND-TOKEN")
    boards = [runtime.board, second]
    assert int(boards[0].GetProject()) != int(boards[1].GetProject())
    for board, token in zip(boards, ("PROJECT-TOKEN", "SECOND-TOKEN")):
        filename = Path(board.GetFileName())
        project = filename.with_suffix(".kicad_pro")
        assert json.loads(project.read_text())["text_variables"]["EXPORT_TEST"] == token
        board.SynchronizeProperties()
        assert _properties(board)["EXPORT_TEST"] == token
        assert pcbnew.SaveBoard(str(filename), board)
        if start == "reopened":
            board = pcbnew.LoadBoard(str(filename))
            runtime.fabrication.Fabrication._own_board_copy(board)
            board.SynchronizeProperties()
            assert _properties(board)["EXPORT_TEST"] == token
        board.SetCurrentVariant("B")
        saved, saved_project = filename.read_bytes(), project.read_bytes()
        identity = int(board.GetProject())
        exporter = runtime.fabrication.Fabrication(SimpleNamespace(settings={}), board)
        exporter.begin_generation(
            runtime.read(board, f"project-{token}"), "A", (), lambda: None
        )
        try:
            clone = exporter._get_plot_board()
            assert int(clone.GetProject()) == identity
            assert _properties(clone)["EXPORT_TEST"] == token
            assert str(clone.GetCurrentVariant()) == "A"
            del clone
        finally:
            exporter.abort_generation()
        gc.collect()
        assert int(board.GetProject()) == identity
        assert _properties(board)["EXPORT_TEST"] == token
        assert str(board.GetCurrentVariant()) == "B"
        assert filename.read_bytes() == saved
        assert project.read_bytes() == saved_project


@pytest.mark.parametrize("copper_layers", [2, 6])
@pytest.mark.parametrize("fonts", ["pending", "retained"])
def test_native_copy_preserves_fonts_layers_and_groups(
    request: pytest.FixtureRequest, tmp_path: Path, copper_layers: int, fonts: str
) -> None:
    """Formatting preserves font data, custom layers, through pads, and nested groups."""
    if isolated_native(request, "KICAD_FORMAT_COPY_CHILD", native="kicad"):
        return
    runtime = request.getfixturevalue("native_runtime")
    pcbnew, fabrication = runtime.pcbnew, runtime.fabrication.Fabrication
    content = (
        f'(kicad_pcb (version {pcbnew.SEXPR_BOARD_FILE_VERSION}) (generator "pcbnew")'
        '(gr_text "Embedded font" (at 10 10) (layer "F.SilkS")'
        '(effects (font (face "DejaVu Sans") (size 1 1))))(embedded_fonts yes))'
    )
    source = tmp_path / "fonts.kicad_pcb"
    source.write_text(content, encoding="utf-8")
    board = fabrication._parse_board(content, "fixture")
    if fonts == "retained":
        formatter = pcbnew.STRING_FORMATTER()
        writer = pcbnew.PCB_IO_KICAD_SEXPR()
        writer.FormatBoardToFormatter(formatter, board)
        content = formatter.GetString().replace(
            "(embedded_fonts yes)", "(embedded_fonts no)"
        )
        assert "(embedded_files" in content, "The fixture must contain a real font"
        source.write_text(content, encoding="utf-8")
        board = fabrication._parse_board(content, "fixture")
    board.SetFileName(str(source))
    board.SetCopperLayerCount(copper_layers)
    board.SetLayerName(pcbnew.F_Cu, "Custom front")
    board.SetLayerName(pcbnew.F_Fab, "Custom fab")
    footprint = pcbnew.FOOTPRINT(board)
    footprint.SetReference("J1")
    pad = pcbnew.PAD(footprint)
    pad.SetNumber("1")
    pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
    pad.SetLayerSet(pcbnew.LSET.AllCuMask())
    footprint.Add(pad)
    board.Add(footprint)
    inner, outer = pcbnew.PCB_GROUP(board), pcbnew.PCB_GROUP(board)
    inner.SetName("inner")
    outer.SetName("outer")
    inner.AddItem(footprint)
    outer.AddItem(inner)
    board.Add(inner)
    board.Add(outer)
    exporter = fabrication(SimpleNamespace(settings={}), board)
    before = exporter._board_content()
    assert ("(embedded_files" in before) is (fonts == "retained")
    saved = source.read_bytes()
    clone, _digest = exporter._copy_variant_board("")
    assert clone.GetCopperLayerCount() == copper_layers
    assert str(clone.GetLayerName(pcbnew.F_Cu)) == "Custom front"
    assert str(clone.GetLayerName(pcbnew.F_Fab)) == "Custom fab"
    cloned_pad = next(iter(clone.FindFootprintByReference("J1").Pads()))
    assert tuple(cloned_pad.GetLayerSet().Seq()) == tuple(pad.GetLayerSet().Seq())
    assert clone.GroupsSanityCheck() == ""
    assert {str(group.GetName()) for group in clone.Groups()} == {"inner", "outer"}
    assert {
        str(group.GetName()): {
            str(member.m_Uuid.AsString()) for member in group.GetItems()
        }
        for group in clone.Groups()
    } == {
        "inner": {str(footprint.m_Uuid.AsString())},
        "outer": {str(inner.m_Uuid.AsString())},
    }
    copied = fabrication(SimpleNamespace(settings={}), clone)._board_content()
    assert copied == before
    assert exporter._board_content() == before
    assert source.read_bytes() == saved

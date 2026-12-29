"""The live board reader agrees with the board-file parser on both gate boards, in real KiCad."""

import importlib.util
import os
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest

from .native_kicad_support import native_bindings

__all__ = ["native_bindings"]

ROOT = Path(__file__).resolve().parents[1]
BOARDS = ROOT / "tests" / "fixtures" / "jlcfootprint" / "boards"
PRO_FIXTURES = ROOT / "tests" / "fixtures" / "jlcfootprint" / "easyeda_pro"


@pytest.fixture
def checker(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Import tools/jlcfootprint/check_live_adapter.py as a module for one test.

    Its dataclasses look their module up in sys.modules, so it is registered
    there while the test runs.
    """
    spec = importlib.util.spec_from_file_location(
        "check_live_adapter", ROOT / "tools" / "jlcfootprint" / "check_live_adapter.py"
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


@pytest.mark.native_kicad
# The gate boards are KiCad 10 files, which KiCad 7 to 9 cannot open, so the test
# runs in the KiCad 10 lane only, as the other KiCad 10 fixtures' tests do.
@pytest.mark.kicad10_impedance
@pytest.mark.skipif(
    os.environ.get("KICAD_JLCPCB_NATIVE_TESTS") != "1",
    reason="Native KiCad tests require an explicit opt-in",
)
@pytest.mark.parametrize(
    ("board", "pro", "footprints"),
    [
        ("corner_case/corner_case.kicad_pcb", False, 47),
        ("corner_case/corner_case.kicad_pcb", True, 47),
        ("pin_functions_and_marks/pin_functions_and_marks.kicad_pcb", True, 16),
    ],
    ids=["corner-case", "corner-case-pro", "pin-functions-and-marks"],
)
def test_the_live_reader_agrees_with_the_board_file(
    native_bindings: SimpleNamespace,
    checker: ModuleType,
    board: str,
    pro: bool,
    footprints: int,
) -> None:
    """Every footprint's pads, courtyard, key and verdict agree between the two readers."""
    pcbnew = native_bindings.pcbnew
    path = BOARDS / board
    result = checker.compare(
        path,
        checker.read_components(pcbnew, path),
        pro_fixtures=PRO_FIXTURES if pro else None,
    )
    assert result.agrees, "\n".join([*result.lines, result.summary()])
    assert (result.footprints, result.resolved) == (footprints, footprints)


def _header(pcbnew: ModuleType, board: object, padstacks: bool) -> object:
    """Return a two-pin through-hole footprint on the front, its pads 2.54 mm apart.

    Where pads have padstacks, each pad's front land is a 1 mm square and its
    back land a 2 mm circle; before them a pad has the one 1 mm square land.
    """
    mm = pcbnew.FromMM
    footprint = pcbnew.FOOTPRINT(board)
    footprint.SetReference("J1")
    footprint.SetFPID(pcbnew.LIB_ID("Connector", "Header_1x02"))
    for number, x in (("1", 0.0), ("2", 2.54)):
        pad = pcbnew.PAD(footprint)
        pad.SetNumber(number)
        pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
        pad.SetLayerSet(pcbnew.PAD.PTHMask())
        pad.SetDrillSize(pcbnew.VECTOR2I(mm(0.8), mm(0.8)))
        pad.SetShape(pcbnew.PAD_SHAPE_RECT)
        pad.SetSize(pcbnew.VECTOR2I(mm(1), mm(1)))
        if padstacks:
            pad.Padstack().SetMode(pcbnew.PADSTACK.MODE_FRONT_INNER_BACK)
            pad.SetShape(pcbnew.B_Cu, pcbnew.PAD_SHAPE_CIRCLE)
            pad.SetSize(pcbnew.B_Cu, pcbnew.VECTOR2I(mm(2), mm(2)))
        pad.SetPosition(pcbnew.VECTOR2I(mm(x), 0))
        # KiCad 7 keeps each pad's footprint-frame position beside its board one.
        keep = getattr(pad, "SetLocalCoord", None)
        if callable(keep):
            keep()
        footprint.Add(pad)
    footprint.SetPosition(pcbnew.VECTOR2I(mm(20), mm(20)))
    board.Add(footprint)
    return footprint


@pytest.mark.native_kicad
@pytest.mark.skipif(
    os.environ.get("KICAD_JLCPCB_NATIVE_TESTS") != "1",
    reason="Native KiCad tests require an explicit opt-in",
)
def test_a_flipped_footprint_keeps_its_pads_lands_and_key(
    native_bindings: SimpleNamespace, checker: ModuleType, tmp_path: Path
) -> None:
    """Flipping a footprint leaves its pads' size, shape and verdict key as they were.

    KiCad swaps a padstack's front and back lands when it flips the footprint,
    so both readers read the land on the footprint's own side: the 1 mm square
    on either side, never the 2 mm circle. Both readings of the saved board agree.
    """
    from jlcfootprint.kicad_adapter import board_part  # noqa: PLC0415
    from kicad_backend.swig.dialects import select  # noqa: PLC0415

    pcbnew = native_bindings.pcbnew
    board = pcbnew.NewBoard(str(tmp_path / "header.kicad_pcb"))
    footprint = _header(pcbnew, board, select(pcbnew).padstacks)
    parts = {}
    for side in ("top", "bottom"):
        if side == "bottom":
            footprint.SetLayerAndFlip(pcbnew.B_Cu)
        path = tmp_path / f"{side}.kicad_pcb"
        pcbnew.SaveBoard(str(path), board)
        components = checker.read_components(pcbnew, path)
        result = checker.compare(path, components)
        assert result.agrees, "\n".join([*result.lines, result.summary()])
        (parts[side],) = (board_part(component) for component in components)

    top, bottom = parts["top"], parts["bottom"]
    assert (top.is_bottom, bottom.is_bottom) == (False, True)
    for part in (top, bottom):
        assert [(p.number, p.width, p.height, p.shape) for p in part.pads] == [
            ("1", 1.0, 1.0, "rect"),
            ("2", 1.0, 1.0, "rect"),
        ]
    assert bottom.footprint_hash == top.footprint_hash

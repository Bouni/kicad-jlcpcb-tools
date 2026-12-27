"""Center CPL positions on soldered pads as a real KiCad board gives them."""

from pathlib import Path

import pytest

from tests.native_kicad_support import place_native_pad
from tests.wx_harness import load_siblings


@pytest.mark.native_kicad
def test_native_position_ignores_npth_and_paste_only_pads(tmp_path: Path) -> None:
    """Real KiCad pads: an NPTH hole with a copper ring and a paste-only pad."""
    pcbnew = pytest.importorskip("pcbnew", reason="KiCad pcbnew is unavailable")
    with load_siblings(
        "_fabrication_position_native_test",
        ("placements", "kicad_backend.swig.read", "kicad_backend.swig.dialects"),
        {},
    ) as loaded:
        board = pcbnew.BOARD()
        board.SetFileName(str(tmp_path / "board.kicad_pcb"))
        footprint = pcbnew.FOOTPRINT(board)
        footprint.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(50), pcbnew.FromMM(60)))
        board.Add(footprint)
        paste = pcbnew.LSET()
        paste.AddLayer(pcbnew.F_Paste)
        for attribute, layers, x, y in (
            (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD.PTHMask(), 0, 0),
            (pcbnew.PAD_ATTRIB_SMD, pcbnew.PAD.SMDMask(), 4, 2),
            (pcbnew.PAD_ATTRIB_NPTH, pcbnew.PAD.PTHMask(), 2, -10),
            (pcbnew.PAD_ATTRIB_SMD, paste, 12, 1),
        ):
            pad = pcbnew.PAD(footprint)
            pad.SetAttribute(attribute)
            pad.SetLayerSet(layers)
            pad.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(1.5), pcbnew.FromMM(1.5)))
            if attribute != pcbnew.PAD_ATTRIB_SMD:
                pad.SetDrillSize(pcbnew.VECTOR2I(pcbnew.FromMM(1), pcbnew.FromMM(1)))
            place_native_pad(pad, pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y)))
            footprint.Add(pad)
        board.GetDesignSettings().SetAuxOrigin(
            pcbnew.VECTOR2I(pcbnew.FromMM(2), pcbnew.FromMM(1))
        )
        dialects = loaded["kicad_backend.swig.dialects"]
        snapshot = loaded["kicad_backend.swig.read"].read_snapshot(
            board, dialects.select(pcbnew)
        )
        (component,) = snapshot.components

        centre = loaded["placements"].placement_centre(component)

    assert centre == (pcbnew.FromMM(52), pcbnew.FromMM(61))
    assert snapshot.aux_origin_nm == (pcbnew.FromMM(2), pcbnew.FromMM(1))

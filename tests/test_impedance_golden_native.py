"""Compare what an impedance approval depends on with stored values.

An approval stops holding, and asks for another review, when a digest of its
board or a reviewed image changes. These tests read whole boards with real
KiCad, then compare the review facts, the digests an approval stores and the
layer plots its images are cropped from with ``tests/golden/impedance``. A
difference means that people would be asked to approve their boards again.

The digests and plots are the same on KiCad 10.0.7 to 10.0.9, so unlike a
gerber's, a difference fails on any build. ``tests/test_golden_outputs.py``
says how to regenerate the files.
"""

from collections.abc import Iterator
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
from typing import Any

import pytest

from impedance.board_snapshot import build_snapshot, read_source
from impedance.matching import analyze
from impedance.model import BoardSnapshot, Config, LayerSettings, Specification
from impedance.render import open_renderer
from impedance.review_tracking import layer_fingerprint, source_fingerprint
from kicad_backend import BoardOutput
from kicad_backend.guards import unguarded
from kicad_backend.swig import SwigBackend
from tests.impedance_snapshot_support import snapshot_board
from tests.native_kicad_support import Editor, native_bindings, requires_native_plotting
from tests.native_wx_support import isolated_native
from tests.rf_impedance_combined import COMBINED_BOARDS
from tests.test_golden_outputs import check_golden, golden_modules

pytestmark = [
    pytest.mark.native_kicad,
    pytest.mark.kicad10_impedance,
    pytest.mark.kicad_golden,
    requires_native_plotting,
]
__all__ = ["golden_modules", "native_bindings"]

_ROOT = Path(__file__).resolve().parents[1]
_CHILD = "KICAD_IMPEDANCE_GOLDEN_CHILD"
_PAIR_CLASS = "USB 90 ohm"


def _child_process(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> bool:
    """Say whether this is the process that reads the board, or start it.

    KiCad reads its color theme from the preferences folder it starts with, so
    the process is given one that selects the built-in theme.
    """
    if os.environ.get(_CHILD) != "1":
        preferences = tmp_path / "preferences"
        (preferences / "10.0").mkdir(parents=True)
        (preferences / "10.0" / "pcbnew.json").write_text(
            '{"appearance":{"color_theme":"_builtin_default"}}\n', encoding="utf-8"
        )
        monkeypatch.setenv("KICAD_CONFIG_HOME", str(preferences))
    return not isolated_native(request, _CHILD, native="kicad")


def _load(pcbnew: Any, source: Path, directory: Path) -> Any:
    """Load a copy of a board and its project, with the same item IDs every time.

    KiCad draws a random ID for each item that a board file or a test adds
    without one, and the digests include the IDs.
    """
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
        if source.with_suffix(suffix).is_file():
            shutil.copy(source.with_suffix(suffix), directory)
    pcbnew.KIID.SeedGenerator(1)
    return pcbnew.LoadBoard(str(directory / source.name))


def _point(pcbnew: Any, x: float, y: float) -> Any:
    """Return a position in millimetres from a golden board's top-left corner."""
    return pcbnew.VECTOR2I(pcbnew.FromMM(100 + x), pcbnew.FromMM(100 + y))


def _track(pcbnew: Any, board: Any, net: str, *points: tuple[float, float]) -> None:
    """Route a net on the top layer: two points draw a line, and three an arc."""
    item = (pcbnew.PCB_TRACK if len(points) == 2 else pcbnew.PCB_ARC)(board)
    item.SetStart(_point(pcbnew, *points[0]))
    item.SetEnd(_point(pcbnew, *points[-1]))
    if len(points) == 3:
        item.SetMid(_point(pcbnew, *points[1]))
    item.SetWidth(pcbnew.FromMM(0.25))
    item.SetLayer(pcbnew.F_Cu)
    if board.FindNet(net) is None:
        board.Add(pcbnew.NETINFO_ITEM(board, net))
    item.SetNet(board.FindNet(net))
    board.Add(item)


def _specification(
    net_class: str, *layers: tuple[str, str], differential: bool = False
) -> Specification:
    """Ask for one impedance on each (signal, reference) pair of layers."""
    return Specification(
        "golden",
        "Golden",
        "90" if differential else "50",
        "differential" if differential else "single_ended",
        net_class,
        tuple(
            LayerSettings(
                layer, (reference,), spacing_nm=100_000 if differential else None
            )
            for layer, reference in layers
        ),
    )


def _digest(records: Any) -> str:
    """Shorten records too long to store, such as every via of a board."""
    return hashlib.sha256(repr(records).encode("utf-8")).hexdigest()


def _review(
    snapshot: BoardSnapshot, specifications: tuple[Specification, ...]
) -> bytes:
    """List what the review reads from the board and the digests it stores."""
    analysis = analyze(Config(enabled=True, specifications=specifications), snapshot)
    assert analysis.sections, "the specifications select no track to review"
    source = source_fingerprint(snapshot)
    record = {
        "layers": snapshot.layers,
        "board_bounds": snapshot.board_bounds,
        "traces": {"count": len(snapshot.traces), "sha256": _digest(snapshot.traces)},
        "copper_features": {
            "count": len(snapshot.copper_features),
            "sha256": _digest(snapshot.copper_features),
        },
        "net_classes": snapshot.net_classes,
        "net_class_memberships": dict(snapshot.net_class_memberships),
        "net_class_error": snapshot.net_class_error,
        "net_class_context_digest": snapshot.net_class_context_digest,
        "differential_pairs": snapshot.differential_pairs,
        "differential_pair_error": snapshot.differential_pair_error,
        "context_digest": snapshot.context_digest,
        "source_fingerprint": source,
        "reviewed_digest": analysis.digest,
        "warnings": analysis.warnings,
        "sections": [section.section_id for section in analysis.sections],
        "layer_approvals": {
            f"{spec.spec_id} {layer}": layer_fingerprint(
                source,
                spec,
                layer,
                [item for item in analysis.sections if item.spec_id == spec.spec_id],
            )
            for spec in specifications
            for layer in sorted(
                {
                    item.layer
                    for item in analysis.sections
                    if item.spec_id == spec.spec_id
                }
            )
        },
    }
    return (json.dumps(record, indent=2) + "\n").encode("utf-8")


def _plots(
    output: BoardOutput, settings_dir: str, layers: tuple[str, ...]
) -> Iterator[tuple[str, bytes]]:
    """Plot each copper layer as a review shows it, over the board's other layers."""
    with open_renderer(output, settings_dir) as renderer:
        for layer in layers:
            # One element to a line, so that a difference names the ones it is in.
            lines = renderer.context_svg(layer).replace("><", ">\n<") + "\n"
            yield f"{layer}.svg", lines.encode("utf-8")


@pytest.mark.parametrize("case", COMBINED_BOARDS, ids=lambda case: case.name)
def test_example_board_reviews_match_their_expected_values(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: Any,
) -> None:
    """The shipped examples: net classes, coupled pairs, vias and many lands."""
    if not _child_process(request, tmp_path, monkeypatch):
        return
    pcbnew = request.getfixturevalue("native_bindings").pcbnew
    source = _ROOT / "examples" / "impedance" / f"{case.name}.kicad_pcb"
    snapshot = snapshot_board(_load(pcbnew, source, tmp_path), pcbnew)
    check_golden(
        f"impedance/{case.name}",
        pcbnew,
        {"review.json": _review(snapshot, case.specifications())},
    )


def test_a_poured_board_review_matches_its_expected_values(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Filled inner pours, and arcs both clear of a via and inside its land."""
    if not _child_process(request, tmp_path, monkeypatch):
        return
    pcbnew = request.getfixturevalue("native_bindings").pcbnew
    source = _ROOT / "tests" / "golden" / "four_layer" / "four_layer.kicad_pcb"
    board = _load(pcbnew, source, tmp_path)
    _track(pcbnew, board, "VCC", (20, 14), (23, 15), (24, 18))
    _track(pcbnew, board, "VCC", (20.1, 14), (20.17, 14.07), (20.1, 14.14))
    assert pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    snapshot = snapshot_board(board, pcbnew)
    backend = SwigBackend(Editor(pcbnew, board))
    check_golden(
        "impedance/four_layer",
        pcbnew,
        {
            "review.json": _review(
                snapshot, (_specification("Default", ("F.Cu", "In1.Cu")),)
            ),
            **dict(_plots(backend, backend.settings_dir(), snapshot.layers)),
        },
    )


def test_a_tuning_pattern_review_matches_its_expected_values(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tracks that belong to a tuning pattern's generator."""
    if not _child_process(request, tmp_path, monkeypatch):
        return
    pcbnew = request.getfixturevalue("native_bindings").pcbnew
    source = _ROOT / "tests/fixtures/impedance_generators/tuning_patterns.kicad_pcb"
    board = _load(pcbnew, source, tmp_path)
    snapshot = snapshot_board(board, pcbnew)
    backend = SwigBackend(Editor(pcbnew, board))
    check_golden(
        "impedance/tuning_patterns",
        pcbnew,
        {
            "review.json": _review(
                snapshot,
                (_specification("Default", ("F.Cu", "B.Cu"), ("B.Cu", "F.Cu")),),
            ),
            **dict(_plots(backend, backend.settings_dir(), snapshot.layers)),
        },
    )


def test_an_output_variant_review_matches_its_expected_values(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy made for an output variant, with the open board's net classes."""
    if not _child_process(request, tmp_path, monkeypatch):
        return
    modules = request.getfixturevalue("golden_modules")
    pcbnew = modules.pcbnew
    source = _ROOT / "tests" / "golden" / "variants" / "variants.kicad_pcb"
    (tmp_path / "variants.kicad_pro").write_text(
        json.dumps(
            {
                "meta": {"filename": "variants.kicad_pro", "version": 3},
                "net_settings": {
                    "classes": [
                        {"name": "Default", "track_width": 0.2},
                        {
                            "name": _PAIR_CLASS,
                            "priority": 0,
                            "track_width": 0.25,
                            "diff_pair_width": 0.25,
                            "diff_pair_gap": 0.1,
                        },
                    ],
                    "meta": {"version": 5},
                    "netclass_patterns": [
                        {"netclass": _PAIR_CLASS, "pattern": "USB_*"}
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    board = _load(pcbnew, source, tmp_path)
    _track(pcbnew, board, "USB_P", (2, 14), (22, 14))
    _track(pcbnew, board, "USB_N", (2, 14.35), (22, 14.35))
    backend = SwigBackend(Editor(pcbnew, board))
    with closing(backend.board_view("Lite")) as view:
        # An approval binds this digest to the variant's name as well, which
        # test_impedance_board_snapshot.py pins.
        source = read_source(view, str(board.GetFileName()), None, unguarded)
        snapshot = build_snapshot(source)
        check_golden(
            "impedance/variants",
            pcbnew,
            {
                "review.json": _review(
                    snapshot,
                    (_specification(_PAIR_CLASS, ("F.Cu", "B.Cu"), differential=True),),
                ),
                **dict(_plots(view, backend.settings_dir(), snapshot.layers)),
            },
        )

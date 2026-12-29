"""What every backend writes and reads for fabrication files."""

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from .support import Board, Part, RecordSpec, Variants, ZoneSpec

MakeBoard = Callable[..., Board]

_PARTS = [Part("R1", records=(RecordSpec("Lite", dnp=True),))]
_VARIANTS = Variants((("Lite", ""),))
_GERBERS = {"board-CuTop.gbr", "board-JLC_NOTES.gbr"}
_DRILL = {
    "board-NPTH-drl_map.pdf",
    "board-NPTH.drl",
    "board-PTH-drl_map.pdf",
    "board-PTH.drl",
}


def _job(api: Any) -> Any:
    """Plot a copper layer and one named like the user's."""
    return api.GerberJob(
        (
            api.GerberLayer("F.Cu", "CuTop", "Top layer"),
            api.GerberLayer("F.Fab", "JLC_NOTES", "JLC_NOTES"),
        ),
        plot_values=True,
        plot_references=True,
        subtract_mask_from_silk=True,
    )


def _names(folder: Path) -> set[str]:
    return {path.name for path in folder.iterdir()}


@pytest.mark.parametrize("copper_count", [1, 2, 4])
def test_layers_have_kicads_names_and_the_users(
    board: MakeBoard, copper_count: int
) -> None:
    """KiCad keeps B.Cu on a board of one copper layer, so the count says more."""
    made = board(_PARTS)
    made.set_layers(copper_count, {"F.Fab": "JLC_Notes", "F.Cu": "Component side"})

    layers = made.backend.layers()

    assert layers.copper_count == copper_count
    names = {layer.name: layer.user_name for layer in layers.enabled}
    assert len(names) == len(layers.enabled)
    assert {name for name in names if name.endswith(".Cu")} == {
        "F.Cu",
        "B.Cu",
        *(f"In{inner}.Cu" for inner in range(1, copper_count - 1)),
    }
    assert names["F.Cu"] == "Component side"
    assert names["F.Fab"] == "JLC_Notes"
    assert names["B.Cu"] == "B.Cu"
    assert {
        *(f"{side}.{layer}" for side in "FB" for layer in ("Mask", "Paste")),
        "F.Silkscreen",
        "B.Silkscreen",
        "Edge.Cuts",
    } <= set(names)


def test_each_layer_and_the_holes_get_files_of_their_own(
    board: MakeBoard, backend_modules: SimpleNamespace, tmp_path: Path
) -> None:
    """They are named for the board, and nothing but them is written."""
    backend = board(_PARTS).backend
    gerbers, drill = tmp_path / "gerbers", tmp_path / "drill"
    gerbers.mkdir()
    drill.mkdir()

    backend.export_gerbers(str(gerbers), _job(backend_modules.api))
    backend.export_drill(str(drill))

    assert _names(gerbers) == _GERBERS
    assert _names(drill) == _DRILL
    assert all(path.stat().st_size for path in (*gerbers.iterdir(), *drill.iterdir()))


def test_a_layer_the_board_does_not_have_is_plotted_all_the_same(
    board: MakeBoard, backend_modules: SimpleNamespace, tmp_path: Path
) -> None:
    """The user may order more copper layers than the board is set to."""
    api = backend_modules.api
    job = api.GerberJob(
        (api.GerberLayer("In2.Cu", "CuIn2", "Inner layer 2"),), True, True, True
    )
    output = tmp_path / "gerbers"
    output.mkdir()

    board(_PARTS).backend.export_gerbers(str(output), job)

    assert _names(output) == {"board-CuIn2.gbr"}


@pytest.mark.parametrize(
    "blocked", ["board-CuTop.gbr", "board-PTH.drl", "board-NPTH.drl"]
)
def test_a_file_that_could_not_be_written_is_an_error(
    board: MakeBoard, backend_modules: SimpleNamespace, tmp_path: Path, blocked: str
) -> None:
    """The archive takes whatever is there, so a file missing from it is not seen."""
    api, output = backend_modules.api, tmp_path / "output"
    (output / blocked).mkdir(parents=True)
    backend = board(_PARTS).backend

    with pytest.raises(api.BackendError):
        if blocked.endswith(".gbr"):
            backend.export_gerbers(str(output), _job(api))
        else:
            backend.export_drill(str(output))


def test_a_layer_kicad_does_not_know_is_refused_before_any_is_plotted(
    board: MakeBoard, backend_modules: SimpleNamespace, tmp_path: Path
) -> None:
    """KiCad's board files call it F.SilkS, but that is not the layer's name."""
    api = backend_modules.api
    job = api.GerberJob(
        (
            api.GerberLayer("F.Cu", "CuTop", "Top layer"),
            api.GerberLayer("F.SilkS", "SilkTop", "Silk top"),
        ),
        True,
        True,
        True,
    )
    output = tmp_path / "gerbers"
    output.mkdir()

    with pytest.raises(api.BackendError, match="no layer named F.SilkS"):
        board(_PARTS).backend.export_gerbers(str(output), job)
    assert _names(output) == set()


def test_a_view_writes_the_same_files_until_it_is_closed(
    variant_board: MakeBoard, backend_modules: SimpleNamespace, tmp_path: Path
) -> None:
    """Its layers are those the open board had when it was made."""
    made = variant_board(_PARTS, _VARIANTS)
    made.set_layers(4, {"F.Fab": "JLC_Notes"})
    view = made.backend.board_view("Lite")
    assert not view.board_changed()
    made.set_layers(2, {})
    assert view.board_changed()
    output = tmp_path / "output"
    output.mkdir()
    job = _job(backend_modules.api)

    layers = view.layers()
    names = {layer.name: layer.user_name for layer in layers.enabled}
    assert layers.copper_count == 4
    assert {"In1.Cu", "In2.Cu"} <= set(names)
    assert names["F.Fab"] == "JLC_Notes"
    view.export_gerbers(str(output), job)
    view.export_drill(str(output))

    assert _names(output) == _GERBERS | _DRILL
    view.close()
    for use in (
        view.layers,
        lambda: view.export_gerbers(str(output), job),
        lambda: view.export_drill(str(output)),
    ):
        with pytest.raises(RuntimeError, match="view is closed"):
            use()


def test_a_view_is_not_plotted_once_its_board_is_closed(
    variant_board: MakeBoard, backend_modules: SimpleNamespace, tmp_path: Path
) -> None:
    """It shows the project's text, which KiCad frees with the board."""
    made = variant_board(_PARTS, _VARIANTS)
    view = made.backend.board_view("Lite")
    made.close()

    for use in (
        lambda: view.export_gerbers(str(tmp_path), _job(backend_modules.api)),
        lambda: view.export_drill(str(tmp_path)),
    ):
        with pytest.raises(backend_modules.api.BoardChanged):
            use()
    view.close()


def test_a_view_tells_when_zones_were_refilled(variant_board: MakeBoard) -> None:
    """What was plotted from it has the copper of before."""
    made = variant_board(_PARTS, _VARIANTS)
    made.add_zone(ZoneSpec("Pour", (10, 10), 5))
    view = made.backend.board_view("Lite")

    made.backend.refill_zones()

    assert view.board_changed()
    view.close()


def test_a_refill_leaves_only_zones_that_can_hold_no_copper(board: MakeBoard) -> None:
    """Each is reported once, with the layers it is empty on and its outline."""
    made = board(_PARTS)
    made.set_layers(2, {"B.Cu": "Solder side"})
    pour = ZoneSpec("Pour", (10, 10), 5)
    sliver = ZoneSpec("Sliver", (20, 10), 0.1, ("F.Cu", "B.Cu"))
    for spec in (pour, sliver):
        made.add_zone(spec)
    backend = made.backend

    before = {zone.name: zone for zone in backend.empty_zones()}
    backend.refill_zones()
    (left,) = backend.empty_zones()

    assert set(before) == {"Pour", "Sliver"}
    assert before["Pour"].contours_nm == (pour.outline,)
    assert not before["Pour"].is_filled
    assert left.uuid == before["Sliver"].uuid
    assert (left.name, left.net) == ("Sliver", "")
    assert [(layer.name, layer.user_name) for layer in left.empty_layers] == [
        ("F.Cu", "F.Cu"),
        ("B.Cu", "Solder side"),
    ]
    assert left.contours_nm == (sliver.outline,)
    assert (left.outline_error, left.position_nm) == ("", None)
    assert not left.is_teardrop
    assert left.is_filled
    assert not left.needs_refill


def test_no_outputs_without_an_open_board(
    board: MakeBoard, backend_modules: SimpleNamespace, tmp_path: Path
) -> None:
    """Nothing is written for a board that was closed."""
    made = board(_PARTS)
    made.close()
    backend, output = made.backend, tmp_path / "output"
    output.mkdir()

    for use in (
        backend.layers,
        backend.empty_zones,
        backend.refill_zones,
        lambda: backend.export_gerbers(str(output), _job(backend_modules.api)),
        lambda: backend.export_drill(str(output)),
    ):
        with pytest.raises(backend_modules.api.BoardChanged):
            use()
    assert _names(output) == set()
    # As for an edit, a refill that found no board leaves the lock tripped.
    assert backend.lock.tripped


@pytest.mark.parametrize("held", ["tripped", "another board"])
def test_a_refused_board_is_not_refilled(
    board: MakeBoard, backend_modules: SimpleNamespace, held: str
) -> None:
    """A refill writes to the board, so the lock is asked before it."""
    made = board(_PARTS)
    made.add_zone(ZoneSpec("Pour", (10, 10), 5))
    if held == "tripped":
        made.backend.lock.trip("The board changed hands")
    else:
        made.backend.lock.admit("the board of before")

    with pytest.raises(backend_modules.api.BoardChanged):
        made.backend.refill_zones()

    (zone,) = made.backend.empty_zones()
    assert zone.name == "Pour"

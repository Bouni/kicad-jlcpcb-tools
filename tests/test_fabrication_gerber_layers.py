"""The layers and settings Fabrication asks the backend to plot."""

from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from tests.wx_harness import load_siblings

_TOP = [
    ("F.Cu", "CuTop", "Top layer"),
    ("F.Silkscreen", "SilkTop", "Silk top"),
    ("F.Mask", "MaskTop", "Mask top"),
    ("F.Paste", "PasteTop", "Paste top"),
]
_BOTTOM_SILK = ("B.Silkscreen", "SilkBottom", "Silk bottom")
_BOTTOM = [
    ("B.Cu", "CuBottom", "Bottom layer"),
    _BOTTOM_SILK,
    ("B.Mask", "MaskBottom", "Mask bottom"),
    ("B.Paste", "PasteBottom", "Paste bottom"),
]
_INNER = [
    ("In1.Cu", "CuIn1", "Inner layer 1"),
    ("In2.Cu", "CuIn2", "Inner layer 2"),
]
_EDGES = ("Edge.Cuts", "EdgeCuts", "Edges")


@pytest.fixture
def make(tmp_path: Path) -> Iterator[Callable[..., Any]]:
    """Return a maker of real generators over a board of the given layers."""
    with load_siblings(
        "_gerber_layer_tests", ("fabrication", "kicad_backend.fake"), {}
    ) as loaded:
        fake = loaded["kicad_backend.fake"]

        def build(
            copper_count: int = 2,
            names: Optional[dict[str, str]] = None,  # noqa: UP045
            board_name: str = "board.kicad_pcb",
            **settings: Any,
        ) -> Any:
            backend = fake.FakeBackend(info=fake.board_info(str(tmp_path / board_name)))
            backend.board_layers = fake.board_layers(copper_count, names)
            parent = SimpleNamespace(settings={"gerber": settings} if settings else {})
            return loaded["fabrication"].Fabrication(parent, backend)

        yield build


def _plotted(fabrication: Any) -> list[tuple[str, str, str]]:
    """Return the layers of the one job the backend was given."""
    (job,) = fabrication.backend.gerber_jobs
    return [(layer.layer, layer.suffix, layer.description) for layer in job.layers]


@pytest.mark.parametrize(
    ("copper_count", "chosen", "expected"),
    [
        (1, None, [*_TOP, _BOTTOM_SILK, _EDGES]),
        (2, None, [*_TOP, *_BOTTOM, _EDGES]),
        (4, None, [*_TOP, *_INNER, *_BOTTOM, _EDGES]),
        (4, 1, [*_TOP, _BOTTOM_SILK, _EDGES]),
        (4, 2, [*_TOP, *_BOTTOM, _EDGES]),
        (1, 4, [*_TOP, *_INNER, *_BOTTOM, _EDGES]),
    ],
)
def test_the_copper_layer_count_decides_the_layers(
    make: Callable[..., Any],
    copper_count: int,
    chosen: Optional[int],  # noqa: UP045
    expected: list[tuple[str, str, str]],
) -> None:
    """The count the user chose wins over the board's own."""
    fabrication = make(copper_count)

    fabrication.generate_geber(chosen)

    assert _plotted(fabrication) == expected


def test_layers_named_for_jlc_are_plotted_last(make: Callable[..., Any]) -> None:
    """Their files take the name in capitals, wherever in it JLC_ stands."""
    fabrication = make(
        names={"F.Fab": "JLC_Fab", "User.1": "my jlc_stiffener", "User.2": "Notes"}
    )

    fabrication.generate_geber()

    assert _plotted(fabrication) == [
        *_TOP,
        *_BOTTOM,
        _EDGES,
        ("F.Fab", "JLC_FAB", "JLC_FAB"),
        ("User.1", "MY JLC_STIFFENER", "MY JLC_STIFFENER"),
    ]


@pytest.mark.parametrize("off", ["", "plot_values", "plot_references", "subtract"])
def test_the_gerber_settings_reach_the_plot(make: Callable[..., Any], off: str) -> None:
    """Each is on until the user turns it off."""
    names = {
        "plot_values": "plot_values",
        "plot_references": "plot_references",
        "subtract": "subtract_mask_from_silk",
    }
    fabrication = make(**({names[off]: False} if off else {}))

    fabrication.generate_geber()

    (job,) = fabrication.backend.gerber_jobs
    assert {name: getattr(job, name) for name in names.values()} == {
        name: name != names.get(off) for name in names.values()
    }


def test_plots_replace_the_previous_ones(make: Callable[..., Any]) -> None:
    """A layer no longer plotted leaves no file behind for the archive."""
    fabrication = make(1)
    folder = Path(fabrication.gerberdir)
    (folder / "board-CuBottom.gbr").write_bytes(b"previous copper")

    fabrication.generate_geber()

    assert {path.name for path in folder.iterdir()} == {
        f"board-{suffix}.gbr" for _layer, suffix, _text in _plotted(fabrication)
    }


@pytest.mark.parametrize("too_long", ["board", "layer"])
def test_a_file_name_too_long_to_write_is_refused_before_anything_is_removed(
    make: Callable[..., Any], too_long: str
) -> None:
    """KiCad adds the layer's suffix to a board name that is legal by itself."""
    fabrication = (
        make(board_name="b" * 245 + ".kicad_pcb")
        if too_long == "board"
        else make(names={"User.1": "JLC_" + "é" * 125})
    )
    previous = Path(fabrication.gerberdir) / "previous.gbr"
    previous.write_bytes(b"previous copper")

    with pytest.raises(
        ValueError, match="Shorten the board filename or custom layer name"
    ):
        fabrication.generate_geber()

    assert previous.read_bytes() == b"previous copper"
    assert fabrication.backend.gerber_jobs == []

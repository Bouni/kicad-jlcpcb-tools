"""What every backend plots of a board for images of it."""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing
import re
from types import SimpleNamespace
from typing import Any
from xml.etree import ElementTree as ET

import pytest

from .support import Board, Part, RecordSpec, TrackSpec, Variants, ZoneSpec, point_nm

MakeBoard = Callable[..., Board]

_PARTS = [Part("R1", records=(RecordSpec("Lite", dnp=True),)), Part("R2")]
_VARIANTS = Variants((("Lite", ""), ("Pro", "")), current="Pro")
_THEME = "_builtin_default"
_LAYERS = ("F.Cu", "B.Cu", "F.SilkS", "B.SilkS", "Edge.Cuts")


@pytest.fixture(params=["board", "view"])
def shown(request: pytest.FixtureRequest) -> Iterator[Callable[[Board], Any]]:
    """Return what plots a board: its backend, or a view it makes."""
    with ExitStack() as views:

        def output(made: Board) -> Any:
            if request.param == "board":
                return made.backend
            view = made.backend.board_view("Lite")
            views.callback(view.close)
            return view

        yield output


def _plots(plotter: Any) -> list[str]:
    """Plot the layers impedance draws its images from, less the time of each plot."""
    return [
        re.sub(r"<title>.*?</title>", "", plotter.plot(layer), flags=re.DOTALL)
        for layer in _LAYERS
    ]


def test_each_layer_is_plotted_by_itself(
    variant_board: MakeBoard, shown: Callable[[Board], Any]
) -> None:
    """All on one page, whose size is in millimetres."""
    made = variant_board(_PARTS, _VARIANTS)
    made.set_layers(4, {"F.Cu": "Component side"})

    with closing(shown(made).layer_plotter(_THEME)) as plotter:
        assert plotter.copper_layers == ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu")
        plots = [ET.fromstring(plot) for plot in _plots(plotter)]  # noqa: S314

    assert {plot.tag for plot in plots} == {"{http://www.w3.org/2000/svg}svg"}
    ((width, height, _box),) = {
        tuple(plot.get(name, "") for name in ("width", "height", "viewBox"))
        for plot in plots
    }
    assert width.endswith("mm")
    assert height.endswith("mm")


def test_plotting_leaves_the_open_board_as_it_was(
    variant_board: MakeBoard, shown: Callable[[Board], Any]
) -> None:
    """The editor goes on showing its own variant."""
    made = variant_board(_PARTS, _VARIANTS)
    before = made.backend.snapshot()

    with closing(shown(made).layer_plotter(_THEME)) as plotter:
        _plots(plotter)

    assert before.current_variant == "Pro"
    assert made.backend.snapshot() == before


def test_an_edit_does_not_change_the_layers_of_a_plotter(
    variant_board: MakeBoard, shown: Callable[[Board], Any]
) -> None:
    """They are as they were when it was made."""
    made = variant_board(_PARTS, _VARIANTS)
    output = shown(made)
    with closing(output.layer_plotter(_THEME)) as plotter:
        before = _plots(plotter)
        made.delete(made.backend.snapshot().components[0].key)
        assert _plots(plotter) == before


def test_the_open_boards_plotter_shows_edits_made_before_it(
    variant_board: MakeBoard,
) -> None:
    """Saved or not."""
    made = variant_board(_PARTS, _VARIANTS)
    with closing(made.backend.layer_plotter(_THEME)) as plotter:
        before = _plots(plotter)
    made.delete(made.backend.snapshot().components[0].key)
    with closing(made.backend.layer_plotter(_THEME)) as plotter:
        assert _plots(plotter) != before


@pytest.mark.parametrize("end", [(50.0, 40.0), (50.0, 1.0)], ids=["askew", "level"])
def test_a_plotter_says_where_the_board_is(
    variant_board: MakeBoard, shown: Callable[[Board], Any], end: tuple[float, float]
) -> None:
    """Without edges there is still a box around what lies on it, a lone track too."""
    made = variant_board([], _VARIANTS)
    with closing(shown(made).layer_plotter(_THEME)) as plotter:
        assert (plotter.edges_nm, plotter.extent_nm) == (None, None)
    made.add_track(TrackSpec("CLK", (1.0, 1.0), end))

    with closing(shown(made).layer_plotter(_THEME)) as plotter:
        assert plotter.edges_nm is None
        left, top, right, bottom = plotter.extent_nm

    (x0, y0), (x1, y1) = point_nm((1.0, 1.0)), point_nm(end)
    assert left < x0
    assert top < y0
    assert right > x1
    assert bottom > y1


@pytest.mark.parametrize("size", [0.1, 5.0])
def test_an_output_says_whether_its_zones_are_filled(
    variant_board: MakeBoard, shown: Callable[[Board], Any], size: float
) -> None:
    """One too small to hold copper counts as filled once KiCad has tried."""
    made = variant_board(_PARTS, _VARIANTS)
    assert shown(made).zones_filled(), "There are none to fill"
    made.add_zone(ZoneSpec("Zone", (20, 10), size))
    assert not shown(made).zones_filled()
    made.backend.refill_zones()
    assert shown(made).zones_filled()
    made.mark_zones()
    assert not shown(made).zones_filled(), "An edit can have outdated its copper"


@pytest.mark.parametrize("marked", [False, True])
def test_a_view_goes_on_saying_whether_the_copper_it_copied_was_up_to_date(
    variant_board: MakeBoard, marked: bool
) -> None:
    """Neither a later edit nor a later refill changes that copper."""
    made = variant_board(_PARTS, _VARIANTS)
    made.add_zone(ZoneSpec("Sliver", (20, 10), 0.1))
    made.backend.refill_zones()
    if marked:
        made.mark_zones()
    with closing(made.backend.board_view("Lite")) as view:
        (made.backend.refill_zones if marked else made.mark_zones)()
        assert view.zones_filled() is not marked
        assert made.backend.zones_filled() is marked


def test_a_layer_kicad_does_not_know_is_refused(
    variant_board: MakeBoard,
    backend_modules: SimpleNamespace,
    shown: Callable[[Board], Any],
) -> None:
    """The plotter can still plot the others."""
    with closing(
        shown(variant_board(_PARTS, _VARIANTS)).layer_plotter(_THEME)
    ) as plotter:
        with pytest.raises(backend_modules.api.BackendError, match="named F.Gone"):
            plotter.plot("F.Gone")
        assert plotter.plot("F.Cu")


def test_a_closed_plotter_plots_nothing(
    variant_board: MakeBoard, shown: Callable[[Board], Any]
) -> None:
    """It can be closed again, and what it plotted can go on being used."""
    output = shown(variant_board(_PARTS, _VARIANTS))
    plotter = output.layer_plotter(_THEME)
    plotter.close()
    plotter.close()
    with pytest.raises(RuntimeError, match="plotter is closed"):
        plotter.plot("F.Cu")
    with closing(output.layer_plotter(_THEME)) as another:
        assert another.plot("F.Cu")


def test_nothing_is_plotted_once_the_board_is_closed(
    variant_board: MakeBoard,
    backend_modules: SimpleNamespace,
    shown: Callable[[Board], Any],
) -> None:
    """Its text variables are the project's, which KiCad frees with the board."""
    made = variant_board(_PARTS, _VARIANTS)
    output = shown(made)
    plotter = output.layer_plotter(_THEME)
    made.close()

    with pytest.raises(backend_modules.api.BoardChanged):
        plotter.plot("F.Cu")
    with pytest.raises(backend_modules.api.BoardChanged):
        output.layer_plotter(_THEME)
    with pytest.raises(backend_modules.api.BoardChanged):
        output.zones_filled()
    plotter.close()


@pytest.mark.parametrize("gone", ["board", "view"])
def test_a_plotter_still_says_where_a_closed_board_was(
    variant_board: MakeBoard, gone: str
) -> None:
    """What it says of the board it read when it was made."""
    made = variant_board(_PARTS, _VARIANTS)
    made.add_track(TrackSpec("CLK", (1.0, 1.0), (5.0, 1.0)))
    view = made.backend.board_view("Lite")
    plotter = view.layer_plotter(_THEME)
    with closing(view.layer_plotter(_THEME)) as other:
        said = (other.extent_nm, other.edges_nm, other.copper_layers)
    (made if gone == "board" else view).close()

    assert said[0] is not None
    assert (plotter.extent_nm, plotter.edges_nm, plotter.copper_layers) == said
    plotter.close()
    view.close()


def test_a_view_is_not_plotted_once_it_is_closed(variant_board: MakeBoard) -> None:
    """The plotter has no copy of its own."""
    view = variant_board(_PARTS, _VARIANTS).backend.board_view("Lite")
    plotter = view.layer_plotter(_THEME)
    view.close()

    with pytest.raises(RuntimeError, match="view is closed"):
        plotter.plot("F.Cu")
    with pytest.raises(RuntimeError, match="view is closed"):
        view.layer_plotter(_THEME)
    with pytest.raises(RuntimeError, match="view is closed"):
        view.zones_filled()
    plotter.close()


class _NoLongerMine(Exception):
    """What a caller's guard raises once it may not read the board any more."""


@pytest.mark.parametrize("asks", ["plotter", "zones"])
def test_a_guard_can_stop_either_question_at_every_read(
    variant_board: MakeBoard, shown: Callable[[Board], Any], asks: str
) -> None:
    """It is asked before the first read and after the last, and nothing hides its no."""
    made = variant_board(_PARTS, _VARIANTS)
    made.add_track(TrackSpec("CLK", (1.0, 1.0), (5.0, 1.0)))
    made.add_zone(ZoneSpec("Pour", (20, 10), 5.0))
    output = shown(made)
    asked = 0
    refuse_at = 0

    def guard() -> None:
        nonlocal asked
        asked += 1
        if asked == refuse_at:
            raise _NoLongerMine

    def ask() -> None:
        if asks == "zones":
            output.zones_filled(guard)
        else:
            output.layer_plotter(_THEME, guard).close()

    ask()
    times = asked
    assert times >= 2
    for refusal in range(1, times + 1):
        asked, refuse_at = 0, refusal
        with pytest.raises(_NoLongerMine):
            ask()
        assert asked == refusal


def test_a_kicad_that_cannot_plot_a_copy_says_so(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """The message names the KiCad it takes."""
    made = board([Part("R1")])
    if made.layer_plots:
        made.backend.layer_plotter(_THEME).close()
        return
    with pytest.raises(backend_modules.api.Unsupported, match="need KiCad 10"):
        made.backend.layer_plotter(_THEME)


def test_a_guards_no_to_a_plotter_wins_over_what_a_closed_board_answers(
    variant_board: MakeBoard, shown: Callable[[Board], Any]
) -> None:
    """The board can close after the guard allowed the read."""
    made = variant_board(_PARTS, _VARIANTS)
    output = shown(made)
    asked = 0

    def guard() -> None:
        nonlocal asked
        asked += 1
        if asked > 1:
            raise _NoLongerMine
        made.close()

    with pytest.raises(_NoLongerMine):
        output.layer_plotter(_THEME, guard)

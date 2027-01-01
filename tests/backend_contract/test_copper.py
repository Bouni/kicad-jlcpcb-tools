"""What every backend reads of a board's copper."""

from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack
from types import SimpleNamespace
from typing import Any

import pytest

from .support import Board, Part, TrackSpec, Variants, ViaSpec, ZoneSpec, point_nm

MakeBoard = Callable[..., Board]

_PARTS = [Part("R1")]
_VARIANTS = Variants((("Lite", ""),))
_STRAIGHT = TrackSpec("CLK", (1.0, 1.0), (5.0, 1.0), layer="B.Cu")
_ARC = TrackSpec("CLK", (5.0, 1.0), (6.0, 2.0), middle=(5.7, 1.3))
_VIA = ViaSpec("CLK", (5.0, 1.0))
_NO_LAYERS: frozenset[str] = frozenset()


def _no_outline(_arc: Any, _lands: Sequence[Any]) -> bool:
    return False


def _routed(make: MakeBoard, *variants: Variants) -> Board:
    """Return a board with a track, a via and an arc."""
    made = make(_PARTS, *variants)
    for spec in (_STRAIGHT, _ARC):
        made.add_track(spec)
    made.add_via(_VIA)
    return made


@pytest.fixture(params=["board", "view"])
def shown(request: pytest.FixtureRequest) -> Iterator[Callable[[Board], Any]]:
    """Return what gives a board's copper: its backend, or a view it makes."""
    with ExitStack() as views:

        def output(made: Board) -> Any:
            if request.param == "board":
                return made.backend
            view = made.backend.board_view("Lite")
            views.callback(view.close)
            return view

        yield output


def test_tracks_and_vias_read_back(
    variant_board: MakeBoard, shown: Callable[[Board], Any]
) -> None:
    """A track is on its own layer; a via has a land on each of the board's."""
    made = variant_board(_PARTS, _VARIANTS)
    made.set_layers(4, {"F.Cu": "Component side"})
    made.add_track(_STRAIGHT)
    made.add_via(_VIA)

    facts = shown(made).copper_facts(_NO_LAYERS, _no_outline)

    assert facts.copper_layers == ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu")
    (track,) = facts.tracks
    assert track.uuid
    assert (track.layer, track.net, track.width_nm) == ("B.Cu", "CLK", 200_000)
    assert (track.start_nm, track.end_nm) == (point_nm((1, 1)), point_nm((5, 1)))
    assert (track.arc_mid_nm, track.outline) == (None, ())
    lands = [land for land in facts.lands if land.kind == "via"]
    assert sorted(land.layer for land in lands) == sorted(facts.copper_layers)
    assert {land.uuid for land in lands} == {lands[0].uuid} != {""}
    assert {(land.net, land.shape, land.center_nm, land.size_nm) for land in lands} == {
        ("CLK", "circle", point_nm((5, 1)), (600_000, 600_000))
    }


def test_copper_is_read_only_where_kicad_gives_it_layer_by_layer(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """An older KiCad is refused, as its lands would all be missing unsaid."""
    made = _routed(board)
    if not made.padstacks:
        with pytest.raises(backend_modules.api.Unsupported):
            made.backend.copper_facts(_NO_LAYERS, _no_outline)
        return

    facts = made.backend.copper_facts(_NO_LAYERS, lambda _arc, _lands: True)

    assert [land.layer for land in facts.lands if land.kind == "via"] == [
        "F.Cu",
        "B.Cu",
    ]
    assert [bool(track.outline) for track in facts.tracks] == [
        bool(track.arc_mid_nm) for track in facts.tracks
    ]
    assert len(facts.tracks) == 2


@pytest.mark.parametrize("wanted", [False, True])
def test_an_arc_has_its_outline_only_where_the_caller_wants_it(
    variant_board: MakeBoard, shown: Callable[[Board], Any], wanted: bool
) -> None:
    """The caller is asked about each arc, and given every land to decide by."""
    asked = []

    def wants_outline(arc: Any, lands: Sequence[Any]) -> bool:
        asked.append((arc.arc_mid_nm, arc.outline, tuple(lands)))
        return wanted

    output = shown(_routed(variant_board, _VARIANTS))
    facts = output.copper_facts(_NO_LAYERS, wants_outline)

    arcs = [track for track in facts.tracks if track.arc_mid_nm]
    assert len(facts.tracks) == 2
    assert [arc.arc_mid_nm for arc in arcs] == [point_nm((5.7, 1.3))]
    assert [bool(arc.outline) for arc in arcs] == [wanted]
    assert asked == [(point_nm((5.7, 1.3)), (), facts.lands)]


def test_records_leave_out_what_lies_on_a_layer_the_caller_names(
    variant_board: MakeBoard, shown: Callable[[Board], Any]
) -> None:
    """Everything else is in them, whatever its layer."""
    made = _routed(variant_board, _VARIANTS)
    made.add_text("drawn by", "F.Fab")
    made.add_text("polarity", "F.Cu")
    output = shown(made)

    every = output.copper_facts(_NO_LAYERS, _no_outline).context_records
    some = output.copper_facts(frozenset({"F.Fab"}), _no_outline).context_records

    assert "drawn by" in "\n".join(every)
    assert "drawn by" not in "\n".join(some)
    for records in (every, some):
        assert "polarity" in "\n".join(records)


def test_reads_are_equal_until_the_copper_changes(
    variant_board: MakeBoard,
) -> None:
    """A view keeps the copper it was made with."""
    made = _routed(variant_board, _VARIANTS)
    view = made.backend.board_view("Lite")
    outputs = (made.backend, view)
    first, viewed = (it.copper_facts(_NO_LAYERS, _no_outline) for it in outputs)
    assert made.backend.copper_facts(_NO_LAYERS, _no_outline) == first
    assert viewed.tracks == first.tracks

    made.add_track(TrackSpec("CLK", (1.0, 8.0), (5.0, 8.0)))
    made.add_text("drawn by", "F.Fab")

    assert len(made.backend.copper_facts(_NO_LAYERS, _no_outline).tracks) == 3
    assert view.copper_facts(_NO_LAYERS, _no_outline) == viewed
    view.close()


def test_a_view_has_the_net_classes_the_open_board_has_now(
    variant_board: MakeBoard,
) -> None:
    """A copy can have lost its own, and an edited class changes no copper."""
    made = _routed(variant_board, _VARIANTS)
    view = made.backend.board_view("Lite")
    before = view.copper_facts(_NO_LAYERS, _no_outline).net_classes
    assert "Controlled" not in dict(before.definitions)

    made.add_net_class("Controlled")

    after = view.copper_facts(_NO_LAYERS, _no_outline).net_classes
    assert after == made.backend.copper_facts(_NO_LAYERS, _no_outline).net_classes
    assert "Controlled" in dict(after.definitions)
    assert not view.board_changed(), "KiCad keeps net classes in the project"
    view.close()


def test_net_classes_are_read_before_the_copper(
    variant_board: MakeBoard, shown: Callable[[Board], Any]
) -> None:
    """A view then needs the open board no more, whatever becomes of it."""
    made = _routed(variant_board, _VARIANTS)

    def edit_a_class(_arc: Any, _lands: Sequence[Any]) -> bool:
        made.add_net_class("Controlled")
        return False

    facts = shown(made).copper_facts(_NO_LAYERS, edit_a_class)

    assert "Controlled" not in dict(facts.net_classes.definitions)


class _NoLongerMine(Exception):
    """What a caller's guard raises once it may not read the board any more."""


def _read_layers(output: Any, guard: Callable[[], None]) -> None:
    """Ask a board which layers it has."""
    output.layers(guard)


def _read_copper(output: Any, guard: Callable[[], None]) -> None:
    """Ask a board for its copper."""
    output.copper_facts(_NO_LAYERS, _no_outline, guard)


@pytest.mark.parametrize("read", [_read_layers, _read_copper])
def test_a_guard_can_stop_the_read_before_it_and_after_it(
    variant_board: MakeBoard,
    shown: Callable[[Board], Any],
    read: Callable[[Any, Callable[[], None]], None],
) -> None:
    """Nothing hides its no."""
    output = shown(_routed(variant_board, _VARIANTS))
    asked = 0
    refuse_at = 0

    def guard() -> None:
        nonlocal asked
        asked += 1
        if asked == refuse_at:
            raise _NoLongerMine

    read(output, guard)
    times = asked
    assert times >= 2
    for refusal in range(1, times + 1):
        asked, refuse_at = 0, refusal
        with pytest.raises(_NoLongerMine):
            read(output, guard)
        assert asked == refusal


@pytest.mark.parametrize("read", [_read_layers, _read_copper])
def test_a_guards_no_wins_over_what_a_closed_board_answers(
    variant_board: MakeBoard,
    shown: Callable[[Board], Any],
    read: Callable[[Any, Callable[[], None]], None],
) -> None:
    """The board can close after the guard allowed the read."""
    made = _routed(variant_board, _VARIANTS)
    output = shown(made)
    asked = 0

    def guard() -> None:
        nonlocal asked
        asked += 1
        if asked > 1:
            raise _NoLongerMine
        made.close()

    with pytest.raises(_NoLongerMine):
        read(output, guard)


def test_a_guard_can_stop_the_read_that_an_outline_was_asked_in(
    variant_board: MakeBoard, shown: Callable[[Board], Any]
) -> None:
    """The board can go while KiCad traces an arc, the last thing it is asked."""
    output = shown(_routed(variant_board, _VARIANTS))
    gone = False

    def lose_the_board(_arc: Any, _lands: Sequence[Any]) -> bool:
        nonlocal gone
        gone = True
        return True

    def guard() -> None:
        if gone:
            raise _NoLongerMine

    with pytest.raises(_NoLongerMine):
        output.copper_facts(_NO_LAYERS, lose_the_board, guard)


@pytest.mark.parametrize("size", [0.1, 5.0])
def test_the_context_says_whether_the_copper_is_up_to_date(
    variant_board: MakeBoard, shown: Callable[[Board], Any], size: float
) -> None:
    """What was approved of it holds again once it is filled as it was."""

    def context() -> tuple[str, ...]:
        facts = shown(made).copper_facts(_NO_LAYERS, _no_outline)
        return tuple(sorted(facts.context_records))

    made = _routed(variant_board, _VARIANTS)
    made.add_zone(ZoneSpec("Zone", (20, 10), size))
    made.backend.refill_zones()
    before = context()
    made.mark_zones()
    assert context() != before
    made.backend.refill_zones()
    assert context() == before


def test_a_view_says_when_the_boards_copper_changed(
    variant_board: MakeBoard,
) -> None:
    """A track is neither a part, a zone nor a layer."""
    made = _routed(variant_board, _VARIANTS)
    view = made.backend.board_view("Lite")
    assert not view.board_changed()

    made.add_track(TrackSpec("CLK", (1.0, 8.0), (5.0, 8.0)))

    assert view.board_changed()
    view.close()


def test_no_copper_is_read_of_a_board_that_was_closed(
    variant_board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """Neither the open board's nor a view's, whose net classes were the board's."""
    made = _routed(variant_board, _VARIANTS)
    view = made.backend.board_view("Lite")
    made.close()

    for output in (made.backend, view):
        with pytest.raises(backend_modules.api.BoardChanged):
            output.copper_facts(_NO_LAYERS, _no_outline)
    view.close()


def test_a_closed_view_has_no_copper(variant_board: MakeBoard) -> None:
    """Its board is gone, though the editor still has the one it was made from."""
    view = _routed(variant_board, _VARIANTS).backend.board_view("Lite")
    view.close()

    with pytest.raises(RuntimeError, match="view is closed"):
        view.copper_facts(_NO_LAYERS, _no_outline)

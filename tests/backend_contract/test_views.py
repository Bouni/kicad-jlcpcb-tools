"""What every backend's view of a design variant does."""

from collections.abc import Callable
from types import SimpleNamespace

import pytest

from .support import Board, Part, RecordSpec, Variants

MakeBoard = Callable[..., Board]

_PARTS = [Part("R1", records=(RecordSpec("Lite", dnp=True),)), Part("R2")]
_VARIANTS = Variants((("Lite", ""), ("Pro", "")), current="Pro")


@pytest.mark.parametrize("variant", ["", "Lite", "Pro"])
def test_a_view_is_there_until_it_is_closed(
    variant_board: MakeBoard, variant: str
) -> None:
    """Opening and closing one leaves the editor on the variant it was showing."""
    backend = variant_board(_PARTS, _VARIANTS).backend
    before = backend.snapshot()
    view = backend.board_view(variant)

    assert view.board is not None
    assert view.variant == variant
    assert not view.closed
    view.close()
    view.close()
    assert view.closed
    with pytest.raises(RuntimeError, match="view is closed"):
        _ = view.board
    with pytest.raises(RuntimeError, match="view is closed"):
        view.text_variables_changed()
    assert before.current_variant == "Pro"
    assert backend.snapshot() == before


@pytest.mark.parametrize("edited", ["", "Lite", "Pro"])
def test_a_view_tells_when_the_open_board_was_edited(
    variant_board: MakeBoard, backend_modules: SimpleNamespace, edited: str
) -> None:
    """An edit in any variant counts, not only one the view shows."""
    backend = variant_board(_PARTS, _VARIANTS).backend
    view = backend.board_view("Lite")
    assert not view.board_changed()
    assert not view.text_variables_changed()

    component = backend.snapshot().components[1]
    edit = backend_modules.api.variant_edit(component, edited, flags=(("dnp", True),))
    backend.apply("toggle", [edit])

    assert view.board_changed()
    view.close()


class _NoLongerMine(Exception):
    """What a caller's guard raises once it may not read the board any more."""


def test_a_guard_can_stop_a_view_at_every_read(variant_board: MakeBoard) -> None:
    """It is asked before the first read and after the last, and nothing hides its no."""
    backend = variant_board(_PARTS, _VARIANTS).backend
    asked = 0
    refuse_at = 0

    def guard() -> None:
        nonlocal asked
        asked += 1
        if asked == refuse_at:
            raise _NoLongerMine

    backend.board_view("Lite", guard).close()
    times = asked
    assert times >= 2
    for refusal in range(1, times + 1):
        asked, refuse_at = 0, refusal
        with pytest.raises(_NoLongerMine):
            backend.board_view("Lite", guard)
        assert asked == refusal
    backend.board_view("Lite").close()


def test_a_guard_refuses_a_view_before_a_missing_board_is_noticed(
    variant_board: MakeBoard,
) -> None:
    """The caller hears its own reason, whichever backend it asks."""
    made = variant_board(_PARTS, _VARIANTS)
    made.close()

    def refuse() -> None:
        raise _NoLongerMine

    with pytest.raises(_NoLongerMine):
        made.backend.board_view("Lite", refuse)


@pytest.mark.parametrize("variant", ["Lite", "Gone"])
def test_a_guards_no_to_a_view_wins_over_what_a_closed_board_answers(
    variant_board: MakeBoard, variant: str
) -> None:
    """The board can close after the guard allowed the read."""
    made = variant_board(_PARTS, _VARIANTS)
    asked = 0

    def guard() -> None:
        nonlocal asked
        asked += 1
        if asked > 1:
            raise _NoLongerMine
        made.close()

    with pytest.raises(_NoLongerMine):
        made.backend.board_view(variant, guard)


def test_a_view_needs_a_variant_the_board_has(
    variant_board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """A name that is gone is refused rather than shown as another variant."""
    backend = variant_board(_PARTS, _VARIANTS).backend

    with pytest.raises(backend_modules.api.BackendError, match="Gone"):
        backend.board_view("Gone")


def test_a_view_needs_an_open_board(
    variant_board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """To be made, and to say what changed since; closing it needs none."""
    made = variant_board(_PARTS, _VARIANTS)
    view = made.backend.board_view("Lite")
    made.close()

    with pytest.raises(backend_modules.api.BoardChanged):
        view.board_changed()
    with pytest.raises(backend_modules.api.BoardChanged):
        view.text_variables_changed()
    with pytest.raises(backend_modules.api.BoardChanged):
        made.backend.board_view("Lite")
    view.close()


def test_a_kicad_without_design_variants_has_no_views(
    board: MakeBoard, backend_modules: SimpleNamespace
) -> None:
    """Not even of Default: there is nothing to switch a copy to."""
    made = board([Part("R1")])
    if made.holds_variants:
        made.backend.board_view("").close()
        return
    with pytest.raises(backend_modules.api.Unsupported, match="no design variants"):
        made.backend.board_view("")

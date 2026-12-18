"""The main window hands the part selector its parts' MPN and PART NUMBER."""

from collections.abc import Callable
from types import ModuleType
from typing import Any, Optional
from unittest.mock import MagicMock

import pytest

from . import part_preferences_test_support as support

mainwindow = support.mainwindow
make_window = support.make_window
Footprint = support.Footprint


def _u1(**fields: str) -> Footprint:
    return Footprint("U1", value="LM358", footprint="SOIC-8", fields=fields)


def _open(
    window: Any,
    mainwindow: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    references: list[str],
    *,
    selector: Optional[Any] = None,
) -> tuple[dict[str, str], list[tuple[str, str]]]:
    """Run Select part on ``references``; return the parts and their field searches."""
    window.footprint_list.GetSelections.return_value = references
    window._part_selector = selector
    opened = MagicMock()
    monkeypatch.setattr(mainwindow, "PartSelectorDialog", opened)

    window.select_part()

    if selector is None:
        (_parent, parts), keywords = opened.call_args
    else:
        opened.assert_not_called()
        (parts,), keywords = selector.update_for.call_args
    return parts, [(prefill.source, prefill.text) for prefill in keywords["prefill"]]


def test_the_selector_gets_the_mpn_then_the_part_number(
    make_window: Callable[..., Any],
    mainwindow: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A part's MPN and PART NUMBER reach the selector ahead of its value search."""
    window = make_window(
        footprints=[_u1(**{"LCSC": "", "Part Number": "ACME-0042", "MPN": "LM358DR"})]
    )

    assert _open(window, mainwindow, monkeypatch, ["U1"]) == (
        {"U1": "LM358 SOIC-8"},
        [("MPN", "LM358DR"), ("PART NUMBER", "ACME-0042")],
    )


def test_an_open_selector_is_retargeted_with_the_new_parts_searches(
    make_window: Callable[..., Any],
    mainwindow: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Select part on an open selector hands it the new parts' searches too."""
    window = make_window(footprints=[_u1(**{"Manufacturer Part": "LM358DR"})])

    parts, prefill = _open(
        window, mainwindow, monkeypatch, ["U1"], selector=MagicMock()
    )

    assert (parts, prefill) == ({"U1": "LM358 SOIC-8"}, [("MPN", "LM358DR")])


@pytest.mark.parametrize(
    ("second", "expected"),
    [
        pytest.param(
            {"MPN": "LM358DR", "PN": "ACME-0042"},
            [("MPN", "LM358DR"), ("PART NUMBER", "ACME-0042")],
            id="all-agree",
        ),
        pytest.param(
            {"MPN": "LM358DT", "PN": "ACME-0042"},
            [("PART NUMBER", "ACME-0042")],
            id="mpns-differ",
        ),
        pytest.param({"LCSC": "C7950"}, [], id="one-has-neither"),
    ],
)
def test_a_multi_selection_shares_only_the_searches_all_parts_agree_on(
    make_window: Callable[..., Any],
    mainwindow: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    second: dict[str, str],
    expected: list[tuple[str, str]],
) -> None:
    """Two op-amps prefill a field's value only when both carry it alike."""
    window = make_window(
        footprints=[
            _u1(MPN="LM358DR", PN="ACME-0042"),
            Footprint("U2", value="LM358", footprint="SOIC-8", fields=second),
        ]
    )

    assert _open(window, mainwindow, monkeypatch, ["U1", "U2"]) == (
        {"U1": "LM358 SOIC-8", "U2": "LM358 SOIC-8"},
        expected,
    )


def test_a_part_gone_from_the_board_offers_no_field_search(
    make_window: Callable[..., Any],
    mainwindow: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A list row whose footprint the board read lacks opens on its value search."""
    window = make_window(
        footprints=[
            _u1(MPN="LM358DR"),
            Footprint("U2", value="LM358", footprint="SOIC-8", fields={"MPN": "X"}),
        ]
    )
    del window.pcbnew.GetBoard().footprints["U2"]
    window._read_board()

    assert _open(window, mainwindow, monkeypatch, ["U1", "U2"])[1] == []
    assert _open(window, mainwindow, monkeypatch, ["U2"]) == (
        {"U2": "LM358 SOIC-8"},
        [],
    )


def test_a_replaced_board_disables_assignment_instead_of_opening(
    make_window: Callable[..., Any],
    mainwindow: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Select part reads the board's fields, so a board swapped out is reported."""
    window = make_window(footprints=[_u1(MPN="LM358DR")])
    window.session.lock.board_token = "a board that was closed"
    window.footprint_list.GetSelections.return_value = ["U1"]
    window._part_selector = None
    opened = MagicMock()
    monkeypatch.setattr(mainwindow, "PartSelectorDialog", opened)

    window.select_part()

    opened.assert_not_called()
    assert window._part_selector is None
    assert window.store is None
    window.project_storage_status.Show.assert_called_with(True)

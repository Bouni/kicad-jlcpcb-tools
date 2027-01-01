"""Generate asks for JLC's footprints first, and goes by what the user does meanwhile."""

from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from jlcfootprint.controller import Waiting

from .modal_test_support import review_pane
from .test_mainwindow_empty_zone_warning import _make_window, mainwindow_module

__all__ = ["mainwindow_module"]


@pytest.fixture
def generating(
    mainwindow_module: tuple[ModuleType, Any], monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    """Return a window whose check has Q1 left to fetch; ``wait`` is how that ends.

    ``press()`` presses Generate.
    """
    mainwindow, wx = mainwindow_module
    window, steps = _make_window(mainwindow, [])
    window.library.read_correction_data.return_value.corrections = ("rule",)
    late = Waiting(("Q1",), 2.0)
    window.session.footprints = SimpleNamespace(
        wanted=True,
        gather=MagicMock(),
        waiting=lambda: late,
        judge=MagicMock(return_value=({}, late)),
    )
    window.fabrication.output_snapshot.jlc_placements = ()

    def begin(_rules: Any, check: Any) -> Any:
        check("board")
        return window.fabrication.output_snapshot

    window.fabrication.begin_ordinary_generation.side_effect = begin
    wait = MagicMock(return_value=mainwindow.WaitResult.ARRIVED)
    monkeypatch.setattr(mainwindow, "wait_for_footprints", wait)
    monkeypatch.setattr(mainwindow, "GenerationReviewDialog", review_pane(wx.ID_OK))
    return SimpleNamespace(
        window=window,
        steps=steps,
        wx=wx,
        wait=wait,
        results=mainwindow.WaitResult,
        press=lambda: mainwindow.JLCPCBTools.generate_fabrication_data(window),
    )


def test_a_part_skipped_by_the_user_does_not_stop_generate(
    generating: SimpleNamespace,
) -> None:
    """The footprints are asked for and waited for, and the CPL gets the rules as well."""
    generating.wait.return_value = generating.results.SKIPPED
    generating.press()

    window = generating.window
    window.session.footprints.gather.assert_called_once_with()
    parent, waiting = generating.wait.call_args.args
    assert parent is window
    assert waiting().references == ("Q1",)
    assert generating.steps[:4] == [
        "Validating corrections",
        "Checking JLC's footprints",
        "Preparing placement data",
        "Reviewing the rotations from JLC's footprints",
    ]
    rules, _check = window.fabrication.begin_ordinary_generation.call_args.args
    assert rules == ("rule",)
    window.fabrication.write_cpl.assert_called_once()
    generating.wx.MessageBox.assert_not_called()


def test_a_part_that_waits_again_after_the_wait_stops_generate(
    generating: SimpleNamespace,
) -> None:
    """Only the user's Skip leaves a part out; the message names the part."""
    generating.press()
    generating.window.fabrication.write_cpl.assert_not_called()
    assert "Q1" in generating.wx.MessageBox.call_args.args[0]


def test_cancel_stops_before_anything_is_prepared(generating: SimpleNamespace) -> None:
    """No file and no error box, and Generate can be pressed again."""
    generating.wait.return_value = generating.results.CANCELLED
    generating.press()

    window = generating.window
    window.fabrication.begin_ordinary_generation.assert_not_called()
    assert generating.steps == ["Validating corrections", "Checking JLC's footprints"]
    window.progress.assert_called_with("Cancelled while waiting for JLC's footprints")
    generating.wx.MessageBox.assert_not_called()
    window.generate_button.Enable.assert_called_with(True)
    assert not window._generating


def test_rules_that_cannot_be_read_stop_generate_before_the_wait(
    generating: SimpleNamespace,
) -> None:
    """They place what the check can't tell, and nobody should wait to hear of them."""
    generating.window.read_valid_corrections_for_generation = MagicMock(
        side_effect=ValueError("Open Corrections Manager to repair them")
    )
    generating.press()
    generating.wait.assert_not_called()
    generating.window.fabrication.begin_ordinary_generation.assert_not_called()
    assert "Open Corrections Manager" in generating.wx.MessageBox.call_args.args[0]


def test_a_check_that_cannot_run_says_how_to_go_on(generating: SimpleNamespace) -> None:
    """The box shows the check's own advice, and nothing is waited for."""
    gather = generating.window.session.footprints.gather
    gather.side_effect = RuntimeError("turn off the setting")
    generating.press()
    generating.wait.assert_not_called()
    message = generating.wx.MessageBox.call_args.args[0]
    assert message == (
        "Fabrication data generation failed during: Checking JLC's footprints\n\n"
        "turn off the setting"
    )


@pytest.mark.parametrize("busy", [True, False])
def test_the_wait_shows_the_ordinary_cursor(
    generating: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, busy: bool
) -> None:
    """The user can press its buttons, so it does not look busy; the rest does."""
    events: list[str] = []
    monkeypatch.setattr(generating.wx, "IsBusy", lambda: busy)
    monkeypatch.setattr(generating.wx, "BeginBusyCursor", lambda: events.append("busy"))
    monkeypatch.setattr(
        generating.wx, "EndBusyCursor", lambda: events.append("ordinary")
    )
    generating.wait.side_effect = lambda *_: (
        events.append("wait") or generating.results.CANCELLED
    )
    generating.press()
    if busy:
        assert events == ["busy", "ordinary", "wait", "busy", "ordinary"]
    else:
        assert events == ["busy", "wait"]

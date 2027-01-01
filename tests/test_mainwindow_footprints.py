"""The parts list's Rotation column, which JLC's footprints fill in as they arrive."""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from . import part_preferences_test_support as support, swig_doubles
from .jlcfootprint_fetch_support import Clock, recorded_client, sot23, unthreaded
from .part_preferences_test_support import Footprint

mainwindow = support.mainwindow
make_window = support.make_window

# The list's Correction column, as datamodel.PartListDataModel numbers it.
CORRECTION = 9


def _transistor(reference: str, lcsc: str = "C2132") -> Footprint:
    """Return a SOT-23 on the board, which JLC draws turned by 180 degrees.

    Its key is its reference.
    """
    part = sot23(reference)
    footprint = Footprint(reference, footprint=part.footprint_name, lcsc=lcsc)
    footprint.uuid = reference
    footprint.pads = [
        swig_doubles.Pad(
            pad.number,
            position=(round(pad.x * 1e6), round(pad.y * 1e6)),
            size=(round(pad.width * 1e6), round(pad.height * 1e6)),
            pin_function=pad.pin_function,
        )
        for pad in part.pads
    ]
    return footprint


class CheckedList:
    """A window over two transistors whose check runs on recorded answers.

    ``cells`` holds the text of each row's correction cell by its footprint's
    key, ``signs`` the glyph of its JLC cell. What the check hands to the
    window's own thread waits in ``handed_over``.
    """

    def __init__(self, mainwindow: Any, window: Any, folder: Path) -> None:
        self.window = window
        self.cells: dict[str, str] = {}
        self.signs: dict[str, str] = {}
        self.handed_over: list[tuple[Any, ...]] = []
        self.checks: list[Any] = []
        self.client = recorded_client()
        window.library.datadir = str(folder)
        window._closing = False
        window.save_settings = MagicMock()
        # The window's own method, where the support module puts a stand-in.
        del window.populate_footprint_list
        window.get_correction = lambda _part, _corrections: "rule"
        window.partlist_data_model.ReplaceAll.side_effect = self._replace
        window.partlist_data_model.set_correction.side_effect = self._set
        # The list's selection is given by key, which is the reference as well.
        window.partlist_data_model.get_key.side_effect = lambda item: item
        mainwindow.wx.CallAfter = lambda *call: self.handed_over.append(call)

    def _replace(self, entries: Any, signs: Any) -> None:
        self.cells.clear()
        self.signs.clear()
        for row, part, _pending in entries:
            self._set(part["key"], row[CORRECTION], signs[part["key"]])

    def _set(self, key: str, correction: str, sign: Any) -> None:
        self.cells[key] = correction
        self.signs[key] = sign.glyph

    @property
    def title(self) -> str:
        """Return the title the column was given last."""
        return self.window.correction_column.SetTitle.call_args.args[0]

    @property
    def has_signs(self) -> bool:
        """Return whether the JLC column is shown."""
        return not self.window.jlc_column.SetHidden.call_args.args[0]

    def set_enabled(self, enabled: bool) -> None:
        """Change the setting, as its box in the Settings dialog does."""
        self.window.update_settings(
            SimpleNamespace(section="jlcfootprint", setting="enabled", value=enabled)
        )

    def answer(self) -> None:
        """Serve the requests the check has queued."""
        self.checks[-1].worker.run_pending()

    def hand_over(self) -> None:
        """Run what waits for the window's own thread."""
        while self.handed_over:
            function, *arguments = self.handed_over.pop(0)
            function(*arguments)


@pytest.fixture
def checked(
    make_window: Callable[..., Any],
    mainwindow: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> CheckedList:
    """Show two transistors in a window whose check has no thread."""
    window = make_window(footprints=[_transistor("Q1"), _transistor("Q2", lcsc="")])
    checked = CheckedList(mainwindow, window, tmp_path)
    module = type(window.session.footprints).refresh.__globals__
    real = module["FootprintCheck"]

    def open_check(cache: Any, verdicts: Any, on_change: Any, *, buckets: Any) -> Any:
        del buckets
        check = unthreaded(
            real, cache, verdicts, on_change, client=checked.client, clock=Clock()
        )
        checked.checks.append(check)
        return check

    monkeypatch.setitem(module, "FootprintCheck", open_check)
    return checked


def test_the_column_shows_the_rules_until_the_check_is_on(
    checked: CheckedList,
) -> None:
    """The setting swaps the columns and what they say, without a restart."""
    window = checked.window
    window.populate_footprint_list()
    assert (checked.title, checked.has_signs) == ("Correction", False)
    assert checked.cells == {"Q1": "rule", "Q2": "rule"}
    assert checked.signs == {"Q1": "", "Q2": ""}

    checked.set_enabled(True)
    assert (checked.title, checked.has_signs) == ("Rotation", True)
    assert checked.cells == {"Q1": "pending", "Q2": "rule"}
    assert checked.signs == {"Q1": "◷", "Q2": ""}
    window.save_settings.assert_called_once_with()

    checked.set_enabled(False)
    assert (checked.title, checked.has_signs) == ("Correction", False)
    assert checked.cells == {"Q1": "rule", "Q2": "rule"}
    assert not window.session.footprints.running


def test_a_verdict_reaches_its_row_on_the_windows_own_thread(
    checked: CheckedList,
) -> None:
    """The check's thread hands the key over; the window writes the cells."""
    checked.set_enabled(True)
    checked.answer()
    assert checked.cells["Q1"] == "pending"
    checked.hand_over()
    assert checked.cells == {"Q1": "180°", "Q2": "rule"}
    assert checked.signs == {"Q1": "✓", "Q2": ""}


def test_footprints_that_share_a_reference_show_a_turn_each(
    checked: CheckedList,
) -> None:
    """None is left waiting, and the arrival, a new number and a new list agree."""
    window = checked.window
    first, second = window.pcbnew.GetBoard().GetFootprints()
    second.reference, second.field.text = first.reference, first.field.text
    # The same transistor, drawn the other way round in KiCad.
    for pad in second.pads:
        pad.position = (-pad.position[0], -pad.position[1])
    shown = ({"Q1": "180°", "Q2": "0°"}, {"Q1": "✓", "Q2": "✓"})
    checked.set_enabled(True)
    assert checked.cells == {"Q1": "pending", "Q2": "pending"}
    checked.answer()
    checked.hand_over()
    assert (checked.cells, checked.signs) == shown

    checked.cells.clear()
    checked.signs.clear()
    window.refresh_corrections([first.reference])
    assert (checked.cells, checked.signs) == shown
    checked.cells.clear()
    checked.signs.clear()
    window.populate_footprint_list()
    assert (checked.cells, checked.signs) == shown


def _close(window: Any) -> None:
    window._closing = True


def _destroy(window: Any) -> None:
    # wx makes a window whose native half is gone falsy, and any use of it raises.
    gone = type("Gone", (type(window),), {"__bool__": lambda _self: False})
    window.__class__ = gone


def _lose_the_board(window: Any) -> None:
    window._set_project_storage_error(OSError("the disk is gone"))


def _drop_the_part(window: Any) -> None:
    window.session.board = replace(window.session.board, components=())


@pytest.mark.parametrize("end", [_close, _destroy, _lose_the_board, _drop_the_part])
def test_a_verdict_that_arrives_too_late_is_dropped(
    checked: CheckedList, end: Callable[[Any], None]
) -> None:
    """No cell is touched once the window closes, is gone or has lost its board or the part."""
    checked.set_enabled(True)
    checked.answer()
    end(checked.window)
    checked.window.partlist_data_model.reset_mock()
    checked.hand_over()
    checked.window.partlist_data_model.set_correction.assert_not_called()


def test_losing_the_board_ends_the_check(checked: CheckedList) -> None:
    """Nothing is fetched for a list that shows no parts."""
    checked.set_enabled(True)
    assert checked.window.session.footprints.running
    _lose_the_board(checked.window)
    assert not checked.window.session.footprints.running


def test_a_new_part_number_is_checked_at_once(checked: CheckedList) -> None:
    """Assigning a number asks for its footprint; the row waits, then shows its turn."""
    checked.set_enabled(True)
    checked.answer()
    checked.hand_over()
    checked.window._apply_lcsc_assignments({"Q2": "C2132"})
    # Another part has the same number and footprint, so this one is known already.
    assert checked.cells["Q2"] == "180°"

    checked.window.footprint_list.GetSelections.return_value = ["Q2"]
    checked.window.remove_lcsc_number()
    assert checked.cells == {"Q1": "180°", "Q2": "rule"}


def test_a_check_that_fails_shows_in_every_row(checked: CheckedList) -> None:
    """The signs it gave before would pass for those of the new one."""
    checked.set_enabled(True)
    checked.answer()
    checked.hand_over()
    window = checked.window
    assert checked.cells["Q1"] == "180°"
    cache = Path(checked.checks[-1].cache.path)
    cache.unlink()
    cache.mkdir()
    outcome = window.session.footprints.recheck()
    checked.hand_over()
    assert not outcome.ok
    assert (checked.cells["Q1"], checked.signs["Q1"]) == ("Unresolved", "‖")


def test_a_new_part_number_that_ends_the_check_shows_in_every_row(
    checked: CheckedList,
) -> None:
    """The cache is gone when it is asked about the number; the next one starts afresh."""
    checked.set_enabled(True)
    checked.answer()
    checked.hand_over()
    Path(checked.checks[-1].cache.path).unlink()
    checked.window._apply_lcsc_assignments({"Q2": "C2286"})
    checked.hand_over()
    assert checked.cells == {"Q1": "Unresolved", "Q2": "Unresolved"}
    assert checked.signs == {"Q1": "‖", "Q2": "‖"}

    checked.window._apply_lcsc_assignments({"Q2": "C2132"})
    checked.hand_over()
    assert checked.cells == {"Q1": "pending", "Q2": "pending"}
    assert checked.signs == {"Q1": "◷", "Q2": "◷"}
    checked.answer()
    checked.hand_over()
    assert checked.cells == {"Q1": "180°", "Q2": "180°"}
    assert checked.signs == {"Q1": "✓", "Q2": "✓"}


def test_a_run_that_ends_the_check_shows_in_every_row(checked: CheckedList) -> None:
    """The cache is gone when Generate asks it about a number assigned in KiCad."""
    checked.set_enabled(True)
    checked.answer()
    checked.hand_over()
    Path(checked.checks[-1].cache.path).unlink()
    window = checked.window
    _first, second = window.pcbnew.GetBoard().GetFootprints()
    second.field.text = "C2286"
    with pytest.raises(RuntimeError, match="can't run: no such table"):
        window.session.footprints.gather()
    checked.hand_over()
    assert checked.cells == {"Q1": "Unresolved", "Q2": "Unresolved"}
    assert checked.signs == {"Q1": "‖", "Q2": "‖"}


def test_a_size_that_cannot_be_saved_is_logged(
    checked: CheckedList, mainwindow: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The details were shown, and the list goes on."""
    monkeypatch.setattr(_Details, "opened", [], raising=False)
    monkeypatch.setattr(
        _Details, "while_open", staticmethod(lambda: None), raising=False
    )
    monkeypatch.setattr(mainwindow, "FootprintDetailsDialog", _Details)
    checked.set_enabled(True)
    checked.window.save_settings.side_effect = PermissionError
    checked.window.logger = MagicMock()
    checked.window.show_footprint_details("Q1")
    checked.window.logger.exception.assert_called_once()


def test_a_part_that_got_no_verdict_shows_its_rule(checked: CheckedList) -> None:
    """The cell goes from waiting to the rule, with the rules as they are by then."""
    window = checked.window
    checked.client.fail_lookups = True
    checked.set_enabled(True)
    assert checked.cells["Q1"] == "pending"
    checked.answer()
    window.get_correction = lambda part, rules: f"{len(rules)} for {part['reference']}"
    window.library.read_correction_data.return_value.corrections = ()
    # KiCad can have another board open by now, which is no reason to lock this one.
    window.session.check_board = MagicMock(side_effect=AssertionError)
    checked.hand_over()
    assert checked.cells["Q1"] == "0 for Q1"
    assert checked.signs["Q1"] == "‖"


def test_rules_that_cannot_be_read_show_where_they_are_needed(
    checked: CheckedList,
) -> None:
    """The warning about them stays with the check on, as some parts can need them."""
    window = checked.window
    window.library.read_correction_data.return_value.corrections = None
    checked.set_enabled(True)
    checked.answer()
    checked.hand_over()
    assert checked.cells == {"Q1": "180°", "Q2": "Unresolved"}
    window.correction_status.Show.assert_called_with(True)


def test_the_right_click_menu_fetches_the_selected_parts_again(
    checked: CheckedList, mainwindow: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The submenu is there with the check on, and leaves out a part without a number."""
    window = checked.window
    window._inclusion_checkboxes = MagicMock()
    window._inclusion_checkboxes.settle_for_menu.return_value = False
    window.footprint_list.GetSelections.return_value = ["Q1", "Q2"]
    append = MagicMock()
    monkeypatch.setattr(mainwindow, "append_footprint_menu", append)
    for name in ("Menu", "MenuItem"):
        monkeypatch.setattr(mainwindow.wx, name, MagicMock(), raising=False)
    window.OnRightDown(MagicMock())
    append.assert_not_called()

    checked.set_enabled(True)
    checked.answer()
    window.OnRightDown(MagicMock())
    _menu, parent, footprints, selected, show, log = append.call_args.args
    assert (parent, footprints) == (window, window.session.footprints)
    assert show == window.show_footprint_details
    assert log == window._show_footprint_action
    assert selected == ["Q1"]
    log(footprints.refetch(selected).messages)
    checked.hand_over()
    assert checked.cells["Q1"] == "pending"
    checked.answer()
    checked.hand_over()
    assert checked.cells["Q1"] == "180°"


def test_what_an_action_finds_on_the_board_shows_in_the_list(
    checked: CheckedList, mainwindow: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A right-click need not activate the window, which reads the board when it does."""
    window = checked.window
    monkeypatch.setattr(_Details, "opened", [])
    monkeypatch.setattr(
        _Details, "while_open", staticmethod(lambda: None), raising=False
    )
    monkeypatch.setattr(mainwindow, "FootprintDetailsDialog", _Details)
    checked.set_enabled(True)
    checked.answer()
    checked.hand_over()
    window.show_footprint_details("Q1")
    (dialog,) = _Details.opened
    footprints = window.session.footprints
    now = [_transistor("Q1", lcsc=""), _transistor("Q3")]
    window.pcbnew.GetBoard().footprints = {each.reference: each for each in now}
    reads = MagicMock(side_effect=window.session.backend.snapshot)
    monkeypatch.setattr(window.session.backend, "snapshot", reads)
    dialog.log(footprints.recheck().messages)
    assert checked.cells == {"Q1": "rule", "Q3": "180°"}
    reads.assert_called_once_with()


class _Details:
    """A details dialog that is open while ``while_open`` runs."""

    opened: list[Any] = []
    while_open: Callable[[], None]

    def __init__(self, parent: Any, *arguments: Any) -> None:
        self.parent = parent
        _footprints, self.read, self.detail, self.log, self.settings = arguments
        self.seen = [self.detail.placement.turn]
        self.opened.append(self)

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *_error: object) -> None:
        self.destroyed = True

    def refresh(self) -> None:
        self.seen.append(self.read().placement.turn)

    def ShowModal(self) -> None:
        type(self).while_open()

    def remember_size(self) -> None:
        self.settings["jlcfootprint"]["details_size"] = [1000, 600]


def test_the_details_follow_the_check_while_they_are_open(
    checked: CheckedList, mainwindow: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An answer or the user's own turn shows at once, there and in the list."""
    window = checked.window
    footprints = window.session.footprints

    def while_open() -> None:
        checked.answer()
        checked.hand_over()
        footprints.set_override(footprints.detail("Q1", ()).part, 90)
        checked.hand_over()
        assert checked.cells["Q1"] == "90° set"

    opened: list[Any] = []
    monkeypatch.setattr(_Details, "opened", opened)
    monkeypatch.setattr(_Details, "while_open", staticmethod(while_open), raising=False)
    monkeypatch.setattr(mainwindow, "FootprintDetailsDialog", _Details)
    checked.set_enabled(True)
    window.save_settings.reset_mock()
    window.show_footprint_details("Q1")
    (dialog,) = opened
    assert dialog.parent is window
    assert dialog.seen == [None, 180, 90]
    assert dialog.destroyed
    assert window.settings["jlcfootprint"]["details_size"] == [1000, 600]
    window.save_settings.assert_called_once_with()

    # Closed, it is left alone; and a part without a number has none.
    footprints.set_override(footprints.detail("Q1", ()).part, None)
    checked.hand_over()
    window.show_footprint_details("Q2")
    assert dialog.seen == [None, 180, 90]
    assert opened == [dialog]


def test_a_board_with_variants_does_not_follow_the_setting(
    checked: CheckedList,
) -> None:
    """Its table has no such column, and its CPL goes by the correction rules."""
    checked.window._variant_mode = True
    checked.window.populate_footprint_list = MagicMock()
    checked.set_enabled(True)
    checked.window.populate_footprint_list.assert_not_called()
    checked.window.save_settings.assert_called_once_with()

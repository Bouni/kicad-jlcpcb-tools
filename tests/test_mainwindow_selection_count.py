"""The main window shows how many footprints the list has selected (#933).

Auto select alike can turn one click into hundreds of selected rows, so the
count is shown below the list and follows every change to the selection: a
click, an alike expansion (whose own selection events are ignored while it
runs), and a list rebuild, which drops or restores the selection without a
selection event on every port.

``mainwindow.py`` only imports with a full set of GUI stubs in place, so these
tests load it through the shared harness.
"""

from unittest.mock import MagicMock

import pytest

from .wx_harness import attach_session, load_mainwindow, load_siblings, wx_stubs

with load_siblings("_selection_count_board", ("kicad_backend.fake",), {}) as _loaded:
    fake = _loaded["kicad_backend.fake"]

mainwindow = load_mainwindow(
    "mainwindow_selection_count_tests",
    wx=wx_stubs(
        Dialog=type("Dialog", (), {}),
        Frame=type("Frame", (), {}),
        NewIdRef=object,
        PostEvent=lambda *_a: None,
    ),
)
JLCPCBTools = mainwindow.JLCPCBTools


class _Item:
    """Stand-in for a DataViewItem; ``row=None`` is the invalid item."""

    def __init__(self, row):
        self.row = row

    def __eq__(self, other):
        """Compare by row, as a DataViewItem compares the item it refers to."""
        return self.row == other.row

    def __hash__(self):
        """Hash by row, to agree with ``__eq__``."""
        return hash(self.row)

    def IsOk(self):
        """Report whether the item refers to a row."""
        return self.row is not None


class _List:
    """A multi-select list whose programmatic calls send no selection event."""

    def __init__(self, rows):
        self.items = [_Item(row) for row in range(rows)]
        self.selected = set()

    def GetSelection(self):
        """Return the selected row, or the invalid item unless exactly one is."""
        if len(self.selected) != 1:
            return _Item(None)
        return self.items[next(iter(self.selected))]

    def GetSelections(self):
        """Return every selected row."""
        return [self.items[row] for row in sorted(self.selected)]

    def GetSelectedItemsCount(self):
        """Return the size of the current selection."""
        return len(self.selected)

    def IsSelected(self, item):
        """Report whether the row is part of the selection."""
        return item.row in self.selected

    def GetCurrentItem(self):
        """Return no focused row; focus is not what these tests are about."""
        return _Item(None)

    def SetSelections(self, items):
        """Replace the selection."""
        self.selected = {item.row for item in items}

    def Select(self, item):
        """Add one row to the selection."""
        self.selected.add(item.row)


class _Label:
    """Record the text a wx.StaticText was last given."""

    def __init__(self):
        self.text = None

    def SetLabel(self, text):
        """Remember the label."""
        self.text = text


@pytest.fixture(autouse=True)
def _item_array(monkeypatch):
    """Stand in for the wx item array the selection is handed as."""
    monkeypatch.setattr(mainwindow.dv, "DataViewItemArray", list, raising=False)


def _window(rows=10, alike_rows=()):
    window = attach_session(object.__new__(JLCPCBTools))
    window.footprint_list = _List(rows)
    window.selection_count_label = _Label()
    window.logger = MagicMock()
    window.auto_select_alike = False
    window.select_alike_in_progress = False
    window.right_toolbar = MagicMock()
    window.pcbnew = MagicMock()
    window.session.backend = fake.FakeBackend()
    window.partlist_data_model = MagicMock()
    window.partlist_data_model.select_alike.return_value = [
        window.footprint_list.items[row] for row in alike_rows
    ]
    return window


def test_a_click_shows_the_new_count():
    """A selection event shows the list's count."""
    window = _window()
    window.footprint_list.selected = {1, 2, 5}

    JLCPCBTools.OnFootprintSelected(window)

    assert window.selection_count_label.text == "Selected components: 3"


def test_clearing_the_selection_shows_zero():
    """An emptied selection reads zero rather than keeping the old count."""
    window = _window()
    window.footprint_list.selected = {1}
    JLCPCBTools.OnFootprintSelected(window)

    window.footprint_list.selected = set()
    JLCPCBTools.OnFootprintSelected(window)

    assert window.selection_count_label.text == "Selected components: 0"


def test_auto_select_alike_shows_the_expanded_count():
    """The count covers the rows the expansion added, not just the click."""
    window = _window(rows=300, alike_rows=[7, 47, 187, 247])
    window.auto_select_alike = True
    window.footprint_list.selected = {7}

    JLCPCBTools.OnFootprintSelected(window)

    assert window.footprint_list.selected == {7, 47, 187, 247}
    assert window.selection_count_label.text == "Selected components: 4"


def test_the_select_alike_button_shows_the_expanded_count():
    """The toolbar action expands without any selection event reaching the list."""
    window = _window(alike_rows=[2, 3, 4])
    window.footprint_list.selected = {2}
    window.selection_count_label.text = "Selected components: 1"

    JLCPCBTools.select_alike_parts(window)

    assert window.selection_count_label.text == "Selected components: 3"


def test_events_sent_during_an_expansion_leave_the_count_to_its_end():
    """Events wxOSX sends from inside SetSelections are left to the expansion."""
    window = _window()
    window.select_alike_in_progress = True
    window.footprint_list.selected = {1, 2}
    window.selection_count_label.text = "Selected components: 1"

    JLCPCBTools.OnFootprintSelected(window)

    assert window.selection_count_label.text == "Selected components: 1"


def test_a_closing_window_leaves_the_label_alone():
    """A window being torn down does not touch its widgets."""
    window = _window()
    window._closing = True
    window.footprint_list.selected = {1, 2}

    JLCPCBTools.OnFootprintSelected(window)

    assert window.selection_count_label.text is None


def test_rebuilding_the_list_shows_the_selection_it_leaves():
    """A reset drops the selection, and not every port reports that."""
    window = _window()
    window.footprint_list.selected = {1, 2}
    window.selection_count_label.text = "Selected components: 2"
    window.store = MagicMock()

    def rebuild():
        window.footprint_list.selected = set()

    window._populate_footprint_rows = rebuild

    JLCPCBTools.populate_footprint_list(window)

    assert window.selection_count_label.text == "Selected components: 0"


def test_a_rebuild_that_restores_the_selection_shows_it_again():
    """Rows put back with Select() after a reset are counted again."""
    window = _window()
    rows = [["R1"], ["R2"], ["R3"]]
    window.footprint_list.selected = {0, 2}
    window.partlist_data_model.get_reference.side_effect = lambda item: rows[item.row][
        0
    ]
    window.partlist_data_model.get_all.side_effect = [
        list(rows),
        [["R1"], ["R2"], ["R3"]],
    ]
    window.partlist_data_model.ObjectToItem.side_effect = lambda row: _Item(
        [r[0] for r in rows].index(row[0])
    )

    def populate():
        window.footprint_list.selected = set()
        window.update_selection_count()

    window.populate_footprint_list = populate

    JLCPCBTools._refresh_footprints_preserving_selection(window)

    assert window.footprint_list.selected == {0, 2}
    assert window.selection_count_label.text == "Selected components: 2"


def test_an_explicit_count_is_shown_as_given():
    """The variant matrix reports its own selection, not the hidden list's."""
    window = _window()
    window.footprint_list.selected = {1}

    JLCPCBTools.update_selection_count(window, 12)

    assert window.selection_count_label.text == "Selected components: 12"


def test_a_window_without_the_layout_has_nothing_to_update():
    """Windows assembled without the full layout skip the count quietly."""
    window = _window()
    del window.selection_count_label
    window.footprint_list = MagicMock()

    JLCPCBTools.update_selection_count(window)

    window.footprint_list.GetSelectedItemsCount.assert_not_called()


def test_a_storage_failure_that_empties_the_list_shows_zero():
    """A click on a board that changed underneath empties the list."""
    window = _window()
    window.footprint_list.selected = {3}
    window.footprint_list.Enable = MagicMock()
    window.partlist_data_model.RemoveAll.side_effect = (
        window.footprint_list.selected.clear
    )
    for name in (
        "assembly_lookup",
        "project_storage_status",
        "upper_toolbar",
        "library",
        "Layout",
    ):
        setattr(window, name, MagicMock())
    window._held_board = MagicMock(side_effect=mainwindow.BoardChanged("moved"))

    JLCPCBTools.OnFootprintSelected(window)

    assert window.store is None
    assert window.selection_count_label.text == "Selected components: 0"


def test_the_hidden_list_does_not_overwrite_the_variant_count():
    """In variant mode only the matrix's own report changes the label."""
    window = _window()
    window._variant_controller = MagicMock()
    window.footprint_list.selected = {1, 2, 3}
    JLCPCBTools.update_selection_count(window, 5)

    JLCPCBTools.update_selection_count(window)

    assert window.selection_count_label.text == "Selected components: 5"


def test_clearing_a_list_without_project_storage_shows_zero():
    """With no store the list is emptied, and the count follows it."""
    window = _window()
    window.footprint_list.selected = {1, 4}
    window.store = None
    window._project_storage_unavailable = True
    window.partlist_data_model.RemoveAll.side_effect = (
        window.footprint_list.selected.clear
    )

    JLCPCBTools.populate_footprint_list(window)

    assert window.selection_count_label.text == "Selected components: 0"

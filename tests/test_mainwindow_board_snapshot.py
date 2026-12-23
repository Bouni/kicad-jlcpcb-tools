"""The window reads the board through its backend and holds the last snapshot."""

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from . import part_preferences_test_support as support, swig_doubles
from .part_preferences_test_support import Footprint, act
from .wx_harness import load_siblings, module

mainwindow = support.mainwindow
make_window = support.make_window

with load_siblings(
    "_board_snapshot_estimator",
    ["bom_widget"],
    {
        "wx": module("wx"),
        "_board_snapshot_estimator.helpers": module("helpers", HighResWxSize=object),
    },
) as _loaded:
    BomEstimatorController = _loaded["bom_widget"].BomEstimatorController

# What the window logs once R2 has two fields named LCSC.
REPEATED_FIELD_NOTE = (
    'Footprint R2 has more than one field named "LCSC". KiCad keeps only the '
    "last one when the board is reopened. Remove the extra field from the "
    "footprint."
)


class CountingBackend:
    """Count the full board reads a window makes, an edit's read-back included."""

    def __init__(self, backend: Any) -> None:
        self.backend = backend
        self.lock = backend.lock
        self.snapshots = 0

    def info(self, guard: Any = None) -> Any:
        """Name the board; this reads no footprints, so it is not counted."""
        return self.backend.info(guard)

    def snapshot(self) -> Any:
        """Read the whole board, counting the read."""
        self.snapshots += 1
        return self.backend.snapshot()

    def edits_needed(self, edits: Any) -> bool:
        """Check a batch."""
        return self.backend.edits_needed(edits)

    def apply(self, label: str, edits: Any) -> Any:
        """Write a batch; the snapshot it returns is a read of the board."""
        self.snapshots += 1
        return self.backend.apply(label, edits)


def _counted(window: Any) -> CountingBackend:
    """Count the window's board reads from now on."""
    window.session.backend = CountingBackend(window.backend)
    return window.backend


def test_lookups_answer_from_the_last_read_until_the_board_is_read_again(
    make_window: Callable[..., Any],
) -> None:
    """A PCB edit shows once the list is rebuilt; single lookups read nothing."""
    window = make_window()
    backend = _counted(window)
    footprint = window.pcbnew.GetBoard().FindFootprintByReference("R1")
    footprint.SetField("LCSC", "C200")

    assert window.store.get_part("R1")["lcsc"] == "C100"
    assert window.store.get_part("R1")["lcsc"] == "C100"
    assert backend.snapshots == 0
    window.populate_footprint_list()
    assert backend.snapshots == 1
    assert window.store.get_part("R1")["lcsc"] == "C200"
    assert backend.snapshots == 1


@pytest.mark.parametrize("action", ["picker", "paste", "apply", "clear"])
def test_each_edit_is_read_back_once_before_its_rows_are_published(
    action: str,
    make_window: Callable[..., Any],
    mainwindow: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The snapshot an edit publishes from already holds the edit."""
    window = make_window(part_preferences={("R_0603", "10k"): "C200"})
    backend = _counted(window)
    published = []
    window.partlist_data_model.set_lcsc.side_effect = lambda ref, lcsc, *_: (
        published.append((lcsc, window.store.get_part(ref)["lcsc"]))
    )

    act(action, window, mainwindow, monkeypatch, "C200")

    expected = "" if action == "clear" else "C200"
    assert (
        window.session.board.by_reference("R1")[0].default.fields["LCSC"].text
        == expected
    )
    assert all(lcsc == stored for lcsc, stored in published)
    # Each action reads the board when it starts and again after its edit;
    # Apply reads it once more to look its selection up.
    assert backend.snapshots == (3 if action == "apply" else 2)


def test_held_board_checks_the_live_board_before_answering(
    make_window: Callable[..., Any], mainwindow: Any
) -> None:
    """A replaced board fails a lookup instead of answering from the old snapshot."""
    window = make_window(footprints=[Footprint("R1")])
    window._read_board()
    replacement = support.Board([Footprint("R1", lcsc="C900")])
    replacement.filename = window.pcbnew.GetBoard().filename
    window.pcbnew.GetBoard = lambda: replacement

    with pytest.raises(mainwindow.BoardChanged):
        window.store.get_part("R1")
    with pytest.raises(mainwindow.BoardChanged):
        window._held_board()


def _shared_uuid_window(make_window: Callable[..., Any]) -> Any:
    """Open a window on a board where R2 has R1's UUID.

    KiCad gives every footprint its own, but a board file can hold two
    footprints with one, and KiCad keeps both when it opens the file.
    """
    footprints = [Footprint("R1", lcsc=""), Footprint("R2", lcsc="C200")]
    footprints[1].uuid = footprints[0].uuid
    return make_window(footprints=footprints)


def test_footprints_sharing_a_uuid_list_like_any_other(
    make_window: Callable[..., Any],
) -> None:
    """Both rows show, each with its own assignment, and nothing stops."""
    window = _shared_uuid_window(make_window)
    _real(window, "populate_footprint_list")

    window.populate_footprint_list()

    assert {
        reference: window.store.get_part(reference)["lcsc"]
        for reference in ("R1", "R2")
    } == {"R1": "", "R2": "C200"}
    assert window._project_storage_unavailable is False


def _repeated_field_window(make_window: Callable[..., Any]) -> Any:
    """Open a window, then give R2 a second LCSC field in the PCB editor.

    KiCad's footprint dialog accepts a second field with a name the footprint
    already has, and keeps both until the board is reopened.
    """
    window = make_window(footprints=[Footprint("R1", lcsc=""), Footprint("R2")])
    footprint = window.pcbnew.GetBoard().footprints["R2"]
    footprint.fields["Second LCSC"] = support.Field("LCSC", "C555")
    return window


def _notes(window: Any) -> list[str]:
    """Return the repeated-field notes the window has logged, as users read them."""
    return [
        call.args[0] % call.args[1:]
        for call in window.logger.warning.call_args_list
        if "more than one field" in call.args[0]
    ]


def _activate(window: Any, active: bool) -> None:
    """Activate or deactivate the window, as switching windows does."""
    window.on_window_activated(
        SimpleNamespace(Skip=lambda: None, GetActive=lambda: active)
    )


def _real(window: Any, name: str) -> None:
    """Run the window's own method where the harness put a stand-in."""
    delattr(window, name)


def _refreshing_window(make_window: Callable[..., Any]) -> Any:
    """Open a window whose activation runs the list, enrichment, stock and estimate.

    Enrichment works out its targets but fetches nothing.
    """
    window = make_window(footprints=[Footprint("R1"), Footprint("R2", lcsc="C200")])
    window.assembly_lookup.request = MagicMock()
    window._why_standard_dialog = None
    window._bom_recompute_scheduled = False
    window.is_catalog_available = lambda: True
    for name in (
        "populate_footprint_list",
        "start_assembly_enrichment",
        "recompute_bom_estimate",
    ):
        _real(window, name)
    window.bom_estimator_board_count = 5
    window.bom_estimator_controller = BomEstimatorController(
        read_parts=window.read_assembly_parts,
        get_part_details=lambda _lcsc: {},
        get_board=window._held_board,
        is_force_standard_enabled=lambda: False,
        set_price_label=MagicMock(),
        set_standard_only_refs=MagicMock(),
        set_summary_text=MagicMock(),
        set_details_button_label=MagicMock(),
        set_order_note=MagicMock(),
    )
    return window


def test_an_activation_reads_the_board_once(
    make_window: Callable[..., Any], mainwindow: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An activation's refresh and the estimate it schedules share one read.

    The list, enrichment, stock concerns and both estimates run on the main
    thread, where nothing can change the board meanwhile. An action still
    reads the board when it starts, and once the window was deactivated a
    scheduled estimate reads it again.
    """
    window = _refreshing_window(make_window)
    backend = _counted(window)

    _activate(window, True)
    window._run_coalesced_bom_recompute()
    assert backend.snapshots == 1

    window.footprint_list.GetSelections.return_value = ["R1"]
    act("paste", window, mainwindow, monkeypatch, "C300")
    assert window.pcbnew.GetBoard().footprints["R1"].field.text == "C300"
    after_paste = backend.snapshots
    assert after_paste > 1

    _activate(window, True)
    assert backend.snapshots == after_paste + 1
    _activate(window, False)
    window._run_coalesced_bom_recompute()
    assert backend.snapshots == after_paste + 2


def test_an_edit_before_the_scheduled_estimate_makes_it_read_again(
    make_window: Callable[..., Any], mainwindow: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An edit is not part of an activation's refresh, so its read no longer stands.

    The edit reads the board when it starts and again once it has written;
    the estimate the refresh scheduled then reads the board for itself.
    """
    window = _refreshing_window(make_window)
    backend = _counted(window)
    _activate(window, True)
    assert backend.snapshots == 1

    window.footprint_list.GetSelections.return_value = ["R1"]
    act("paste", window, mainwindow, monkeypatch, "C300")
    after_paste = backend.snapshots
    window._run_coalesced_bom_recompute()

    assert backend.snapshots == after_paste + 1


def test_a_read_inside_a_refresh_still_checks_the_live_board(
    make_window: Callable[..., Any], mainwindow: Any
) -> None:
    """Later reads in the block take the first one only while the board is the same."""
    window = make_window(footprints=[Footprint("R1")])
    replacement = support.Board([Footprint("R1", lcsc="C900")])
    replacement.filename = window.pcbnew.GetBoard().filename

    with window._reading_once():
        first = window._read_board()
        assert window._read_board() is first
        window.pcbnew.GetBoard = lambda: replacement
        with pytest.raises(mainwindow.BoardChanged):
            window._read_board()


def test_two_fields_of_one_name_are_noted_once_per_activation(
    make_window: Callable[..., Any], mainwindow: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The list keeps working and shows the later field; the log says so once.

    The first list rebuild after an activation notes it. Rebuilds and
    actions within the same activation do not repeat it.
    """
    window = _repeated_field_window(make_window)
    _real(window, "populate_footprint_list")
    board = window.pcbnew.GetBoard()

    window.populate_footprint_list()
    assert _notes(window) == [REPEATED_FIELD_NOTE]
    assert window.store.get_part("R2")["lcsc"] == "C555"

    # Showing the window activates it; Hide BOM rebuilds the list.
    _activate(window, True)
    window.populate_footprint_list()
    window.footprint_list.GetSelections.return_value = ["R1"]
    act("paste", window, mainwindow, monkeypatch, "C200")
    assert board.footprints["R1"].field.text == "C200"
    assert _notes(window) == [REPEATED_FIELD_NOTE]

    _activate(window, False)
    _activate(window, True)
    assert _notes(window) == [REPEATED_FIELD_NOTE] * 2
    assert window._project_storage_unavailable is False
    window.project_storage_status.SetLabel.assert_not_called()


@pytest.mark.parametrize("action", ["picker", "paste", "enter", "apply", "clear"])
def test_actions_resolve_references_in_the_snapshot(
    action: str,
    make_window: Callable[..., Any],
    mainwindow: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """References resolve in the board read; only the edit touches SWIG objects."""
    window = make_window(part_preferences={("R_0603", "10k"): "C200"})
    board = window.pcbnew.GetBoard()

    def no_reference_lookup(_reference: str) -> None:
        raise AssertionError("looked a reference up on the live board")

    monkeypatch.setattr(board, "FindFootprintByReference", no_reference_lookup)

    act(action, window, mainwindow, monkeypatch, "C200")

    assert board.footprints["R1"].field.text == ("" if action == "clear" else "C200")


@pytest.mark.parametrize("bom, pos, bits", [(True, False, 8), (False, True, 4)])
def test_toggles_flip_the_flags_the_snapshot_read(
    make_window: Callable[..., Any], bom: bool, pos: bool, bits: int
) -> None:
    """Exclusion toggles start from the board read and edit the footprint it named."""
    window = make_window(footprints=[Footprint("R1", bom=True, pos=True)])
    footprint = window.pcbnew.GetBoard().footprints["R1"]

    window._toggle_exclusions(bom=bom, pos=pos)

    assert footprint.attributes == 12 - bits
    assert window.session.board.by_reference("R1")[0].default.exclude_from_bom is (
        not bom
    )
    # The row shows the flags the board now holds, both of them.
    window.partlist_data_model.set_bom_pos.assert_called_once_with(
        "R1", exclude_from_bom=not bom, exclude_from_pos=not pos
    )


def test_a_toggle_that_is_not_written_leaves_the_list_as_it_was(
    make_window: Callable[..., Any], mainwindow: Any
) -> None:
    """While generation runs, nothing is written and no row changes."""
    window = make_window(footprints=[Footprint("R1")])
    window.session.generating = True

    window._toggle_exclusions(bom=True, pos=True)

    assert window.pcbnew.GetBoard().footprints["R1"].attributes == 0
    window.partlist_data_model.set_bom_pos.assert_not_called()
    mainwindow.wx.PostEvent.assert_not_called()


@pytest.mark.parametrize("action", ["picker", "paste", "enter", "clear", "toggle"])
def test_a_write_that_could_not_be_undone_stops_every_later_action(
    make_window: Callable[..., Any],
    mainwindow: Any,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    """Until the plugin is reopened, nothing more is written to the board."""
    first, second = Footprint("R1"), Footprint("R2", fields={})
    window = make_window(footprints=[first, second])
    set_field = second.SetField

    def write_then_fail(name: str, text: str) -> None:
        set_field(name, text)
        raise RuntimeError("write failed after changing the field")

    second.SetField = write_then_fail
    second.Remove = MagicMock(side_effect=RuntimeError("cannot restore"))
    rows = dict(window.test_rows)
    window._apply_lcsc_assignments({"R1": "C200", "R2": "C200"})
    assert window.session.lock.tripped
    # The user retries with the storage notice gone and the list still shown.
    del second.SetField, second.Remove
    window._set_project_storage_error(None)
    window.store = mainwindow.Store(window, window.project_path)
    window.test_rows.update(rows)
    window.footprint_list.GetSelections.return_value = ["R1"]
    before = (first.field.text, first.attributes)

    if action == "toggle":
        window._toggle_exclusions(bom=True, pos=False)
    else:
        act(action, window, mainwindow, monkeypatch, "C300")

    assert (first.field.text, first.attributes) == before
    assert window._project_storage_unavailable is True


@pytest.mark.parametrize("action", ["picker", "paste", "enter", "clear", "toggle"])
def test_an_edit_of_a_footprint_with_two_fields_of_one_name_writes_each(
    make_window: Callable[..., Any],
    mainwindow: Any,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    """Both of R2's LCSC fields take the number or are cleared; the log says so.

    KiCad keeps the later field when the board is reopened, so writing both
    keeps the edit whichever it is, and neither is removed. The exclusion
    toggles write no field and say nothing about R2's.
    """
    window = _repeated_field_window(make_window)
    board = window.pcbnew.GetBoard()

    if action == "toggle":
        window._toggle_exclusions(bom=True, pos=False)
    else:
        act(action, window, mainwindow, monkeypatch, "C200")

    lcsc = {"clear": "", "toggle": None}.get(action, "C200")
    texts = [f.text for f in board.footprints["R2"].GetFields() if f.name == "LCSC"]
    assert texts == (["C100", "C555"] if lcsc is None else [lcsc, lcsc])
    assert board.footprints["R2"].GetAttributes() == (0x08 if lcsc is None else 0)
    holds = {"": "each is now empty", None: ""}.get(lcsc, f"each now holds {lcsc}")
    assert [
        call.args[0]
        for call in window.logger.warning.call_args_list
        if "more than one field named" in call.args[0] and "each" in call.args[0]
    ] == (
        [f'Footprint R2 has more than one field named "LCSC"; {holds}.']
        if holds
        else []
    )
    if lcsc is not None:
        assert window.store.get_part("R2")["lcsc"] == lcsc
    assert window._project_storage_unavailable is False


@pytest.mark.parametrize(
    "action", ["picker", "paste", "enter", "clear", "toggle", "select"]
)
def test_actions_skip_and_name_footprints_sharing_a_uuid(
    make_window: Callable[..., Any],
    mainwindow: Any,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    """R2 has R1's UUID; an action on R2 and R3 edits R3 and names R2.

    The part selector is given every footprint, so it names R1 as well.
    Selecting R2 still selects R2.
    """
    footprints = [
        Footprint("R1", lcsc=""),
        Footprint("R2", lcsc="C200"),
        Footprint("R3", lcsc="C100"),
    ]
    footprints[1].uuid = footprints[0].uuid
    window = make_window(footprints=footprints)
    board = window.pcbnew.GetBoard()
    window.footprint_list.GetSelections.return_value = (
        ["R2"] if action == "select" else ["R2", "R3"]
    )
    selected = []
    for footprint in board.footprints.values():
        monkeypatch.setattr(
            footprint,
            "SetSelected",
            lambda fp=footprint: selected.append(fp.reference),
            raising=False,
        )

    if action == "toggle":
        window._toggle_exclusions(bom=True, pos=False)
    elif action == "select":
        window.select_alike_in_progress = False
        window.auto_select_alike = False
        window.enable_part_specific_toolbar_buttons = MagicMock()
        window.pcbnew.GetCurrentSelection = lambda: []
        window.pcbnew.Refresh = MagicMock()
        window.footprint_list.GetSelectedItemsCount.return_value = 1
        window.OnFootprintSelected()
    else:
        act(action, window, mainwindow, monkeypatch, "C300")

    third = {
        "picker": ("C300", 0),
        "paste": ("C300", 0),
        "enter": ("C300", 0),
        "clear": ("", 0),
        "toggle": ("C100", 8),
        "select": ("C100", 0),
    }[action]
    assert [
        (footprint.field.text, footprint.GetAttributes())
        for footprint in board.footprints.values()
    ] == [("", 0), ("C200", 0), third]
    skipped = {"picker": ["R1", "R2"], "select": []}.get(action, ["R2"])
    assert [
        call.args[0]
        for call in window.logger.warning.call_args_list
        if "shares its UUID" in call.args[0]
    ] == [
        f"Skipped {reference}: it shares its UUID with another footprint, "
        "so it can't be told apart from it for certain."
        for reference in skipped
    ]
    assert selected == (["R2"] if action == "select" else [])
    assert window._project_storage_unavailable is False


def test_opening_preferences_pass_over_a_part_whose_earlier_field_is_filled(
    make_window: Callable[..., Any],
) -> None:
    """Text in any field of a repeated name occupies the part, so the rest still fill.

    R2's later LCSC field is empty, so the list shows no number for it, but
    its first one holds C100, which a preference must not overwrite.
    """
    window = make_window(
        footprints=[Footprint("R1", lcsc=""), Footprint("R2")],
        part_preferences={("R_0603", "10k"): "C200"},
    )
    board = window.pcbnew.GetBoard()
    board.footprints["R2"].fields["Second LCSC"] = support.Field("LCSC", "")

    window._fill_empty_lcsc_assignments_from_part_preferences()

    assert [footprint.field.text for footprint in board.footprints.values()] == [
        "C200",
        "C100",
    ]
    assert (
        "Skipped part preference for R2: field 'LCSC' already contains 'C100'."
        in support.info_messages(window)
    )


def _listed_rows(window: Any) -> list[list[Any]]:
    """Return the rows the list rebuild handed the model, in order."""
    (entries,), _kwargs = window.partlist_data_model.ReplaceAll.call_args
    return [row for row, _part, _pending in entries]


def test_rows_show_each_parts_side_and_dnp_from_the_board_read(
    make_window: Callable[..., Any], mainwindow: Any
) -> None:
    """The DNP column and the side column (a layer number) come from the records."""
    bottom = Footprint("R2", dnp=True)
    bottom.flipped = True
    window = make_window(footprints=[Footprint("R1"), bottom])
    window.hide_bom_parts = window.hide_pos_parts = False

    mainwindow.JLCPCBTools._populate_footprint_rows(window)

    rows = {row[0]: row for row in _listed_rows(window)}
    # The list's DNP and Side columns, as datamodel.PartListDataModel numbers them.
    dnp, side = 8, 10
    assert {reference: (row[dnp], row[side]) for reference, row in rows.items()} == {
        "R1": (0, "0"),
        "R2": (1, "2"),
    }


def test_rows_of_a_repeated_reference_show_the_first_footprints_side_and_dnp(
    make_window: Callable[..., Any], mainwindow: Any
) -> None:
    """Each row with a repeated reference takes DNP and side from the first match.

    KiCad's lookup by reference finds the first footprint in board order; the
    rows keep their own assignment and exclusions.
    """
    first = Footprint("R1", lcsc="C1")
    second = Footprint("R1", lcsc="C2", dnp=True, bom=True)
    second.flipped = True
    second.uuid = "second-r1"
    board = swig_doubles.Board([first, second, Footprint("R2")])
    window = make_window(board=board)
    window.hide_bom_parts = window.hide_pos_parts = False

    mainwindow.JLCPCBTools._populate_footprint_rows(window)

    # The list's LCSC, BOM, DNP and Side columns, as datamodel numbers them.
    lcsc, bom, dnp, side = 3, 6, 8, 10
    assert [
        (row[0], row[lcsc], row[bom], row[dnp], row[side])
        for row in _listed_rows(window)
    ] == [
        ("R1", "C1", False, 0, "0"),
        ("R1", "C2", True, 0, "0"),
        ("R2", "C100", False, 0, "0"),
    ]


def test_selecting_rows_selects_their_footprints_in_the_editor(
    make_window: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each selected row's footprint, found in the board read, is selected in KiCad."""
    footprints = [Footprint("R1"), Footprint("R2"), Footprint("R3")]
    window = make_window(footprints=footprints)
    board = window.pcbnew.GetBoard()

    def no_reference_lookup(_reference: str) -> None:
        raise AssertionError("looked a reference up on the live board")

    monkeypatch.setattr(board, "FindFootprintByReference", no_reference_lookup)
    selected = []
    for footprint in footprints:
        monkeypatch.setattr(
            footprint,
            "SetSelected",
            lambda fp=footprint: selected.append(fp.reference),
            raising=False,
        )
    window.select_alike_in_progress = False
    window.auto_select_alike = False
    window.enable_part_specific_toolbar_buttons = MagicMock()
    window.pcbnew.GetCurrentSelection = lambda: []
    window.pcbnew.Refresh = MagicMock()
    window.footprint_list.GetSelections.return_value = ["R1", "R3"]
    window.footprint_list.GetSelectedItemsCount.return_value = 2

    window.OnFootprintSelected()

    assert sorted(selected) == ["R1", "R3"]
    window.pcbnew.Refresh.assert_called_once_with()


def test_a_read_back_that_finds_another_board_stops_further_edits(
    make_window: Callable[..., Any], mainwindow: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An edit's read-back belongs to the edit: another board fails it as an edit."""
    window = make_window()
    replacement = support.Board([Footprint("R1", lcsc="C900")])
    replacement.filename = window.pcbnew.GetBoard().filename

    def run_then_replace(apply: Callable[[], None]) -> None:
        apply()
        window.pcbnew.GetBoard = lambda: replacement

    window.session.backend = mainwindow.SwigBackend(
        window.pcbnew, commit=run_then_replace, lock=window.session.lock
    )

    act("picker", window, mainwindow, monkeypatch, "C200")

    assert window.session.lock.tripped
    assert window._project_storage_unavailable is True


def test_a_read_back_that_fails_after_the_edit_is_kept_stops_further_edits(
    make_window: Callable[..., Any], mainwindow: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A toggle whose board can't be read again leaves no row to toggle back.

    The flag stays on the board, and the parts list, which no longer shows
    it, is taken away with every action, saying why.
    """
    window = make_window(footprints=[Footprint("R1")])
    board = window.pcbnew.GetBoard()

    def unreadable() -> list[Any]:
        raise RuntimeError("footprint list unavailable")

    def run_then_fail_reads(apply: Callable[[], None]) -> None:
        apply()
        monkeypatch.setattr(board, "GetFootprints", unreadable)

    window.session.backend = mainwindow.SwigBackend(
        window.pcbnew, commit=run_then_fail_reads, lock=window.session.lock
    )

    window._toggle_exclusions(bom=True, pos=False)

    assert board.footprints["R1"].GetAttributes() == 8
    assert window.session.lock.tripped
    window.partlist_data_model.set_bom_pos.assert_not_called()
    assert window._project_storage_unavailable is True
    assert window.project_storage_status.SetToolTip.call_args.args[0] == (
        "A board edit was applied to the open PCB, but the PCB could not be read "
        "again. Inspect the PCB and reopen JLCPCB Tools. (footprint list unavailable)"
    )
    # Every later check of the board gives the same reason.
    for check in (window.session.check_board, window._legacy_board):
        with pytest.raises(mainwindow.BoardChanged, match="applied to the open PCB"):
            check()

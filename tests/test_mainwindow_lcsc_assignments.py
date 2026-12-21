"""Complete LCSC assignment actions, native failure recovery and board lifetimes."""

from collections.abc import Callable
from contextlib import closing
from copy import deepcopy
import importlib
import sqlite3
from types import MethodType, SimpleNamespace
from typing import Any, Optional
from unittest.mock import MagicMock
import weakref

import pytest

from . import part_preferences_test_support as support
from .part_preferences_test_support import (
    Board,
    Footprint,
    act,
    info_messages,
    project_rows,
    reject_second_native_update,
)

mainwindow = support.mainwindow
make_window = support.make_window


def test_native_refresh_failure_still_publishes_successful_assignment(
    make_window: Callable[..., Any], mainwindow: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A redraw failure cannot turn a completed native edit into a stale GUI choice."""
    window = make_window()
    window.pcbnew.Refresh = MagicMock(side_effect=RuntimeError("native redraw failed"))

    window.assign_parts(
        SimpleNamespace(references=["R1"], lcsc="C200", type="Basic", stock=27)
    )

    assert window.pcbnew.GetBoard().footprints["R1"].field.text == "C200"
    assert window.store.get_part("R1")["lcsc"] == "C200"
    assert window.test_rows["R1"]["lcsc"] == "C200"
    assert window.library.get_all_part_preferences() == [["R_0603", "10k", "C200"]]
    window.start_assembly_enrichment.assert_called_once_with(["R1"])
    mainwindow.wx.PostEvent.assert_called_once()
    assert window._project_storage_unavailable is False
    assert "after apply LCSC assignments: native redraw failed" in caplog.text


def test_board_replacement_after_assignment_disables_stale_feedback(
    make_window: Callable[..., Any],
) -> None:
    """A native redraw switching boards cannot publish the old board's cached facts.

    The assignment was written all the same, so its log lines still appear.
    """
    window = make_window()
    window.store.cache_lcsc_metadata("C200", "SMT", 2)
    original = window.pcbnew.GetBoard()
    replacement = Board([Footprint("R1", lcsc="C300")])
    replacement.filename = original.filename

    def replace_board() -> None:
        window.pcbnew.GetBoard = lambda: replacement

    window.pcbnew.Refresh = replace_board

    window.assign_parts(
        SimpleNamespace(references=["R1"], lcsc="C200", type="Basic", stock=27)
    )

    assert original.footprints["R1"].field.text == "C200"
    assert replacement.footprints["R1"].field.text == "C300"
    assert window.store is None and window._project_storage_unavailable
    assert window.test_rows == {}
    window.footprint_list.Enable.assert_called_with(False)
    window.start_assembly_enrichment.assert_not_called()
    logged = [call.args[0] for call in window.logger.info.call_args_list]
    assert any(text.startswith("Saved 1 part preference(s).") for text in logged)


@pytest.mark.parametrize("lcsc", ["C200", ""])
def test_external_board_assignment_is_immediately_authoritative(
    make_window: Callable[..., Any], lcsc: str
) -> None:
    """PCB edits, including clearing a part, win at the next read of the board."""
    window = make_window()
    footprint = window.pcbnew.GetBoard().FindFootprintByReference("R1")
    footprint.SetField("LCSC", lcsc)

    assert window.store.read_all()[0]["lcsc"] == lcsc
    assert window.store.get_part("R1")["lcsc"] == lcsc
    window.populate_footprint_list()
    assert window.test_rows["R1"]["lcsc"] == lcsc


@pytest.mark.parametrize("action", ["picker", "paste", "enter", "apply", "clear"])
def test_later_native_assignment_failure_restores_all_aliases_and_ui(
    make_window: Callable[..., Any],
    mainwindow: Any,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    """A later native setter failure cannot leave a partly accepted selection."""
    footprints = [
        Footprint("R1", fields={"LCSC": "C100", "JLCPCB": "C101"}),
        Footprint("R2", fields={"LCSC": "C200", "JLCPCB": "C201"}),
    ]
    window = make_window(footprints=footprints)
    window.library.save_part_preferences([("R_0603", "10k", "C999")])
    before_fields = [
        {name: field.text for name, field in fp.fields.items()} for fp in footprints
    ]
    before_rows = deepcopy(window.test_rows)
    before_preferences = window.library.get_all_part_preferences()
    original = footprints[1].SetField

    def reject_assignment(name: str, value: str) -> None:
        if value not in {"C200", "C201"}:
            raise RuntimeError("later native assignment rejected")
        original(name, value)

    monkeypatch.setattr(footprints[1], "SetField", reject_assignment)

    act(action, window, mainwindow, monkeypatch)

    assert [
        {name: field.text for name, field in fp.fields.items()} for fp in footprints
    ] == before_fields
    assert window.test_rows == before_rows
    assert window.library.get_all_part_preferences() == before_preferences
    window.partlist_data_model.set_lcsc.assert_not_called()
    window.partlist_data_model.remove_lcsc_number.assert_not_called()
    window.start_assembly_enrichment.assert_not_called()
    mainwindow.wx.PostEvent.assert_not_called()


@pytest.mark.parametrize("action", ["picker", "paste", "enter", "apply"])
def test_assignment_syncs_board_store_model_and_survives_store_reopen(
    action: str,
    make_window: Callable[..., Any],
    mainwindow: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All assignment paths agree after recreating the adapter for the same live PCB."""
    window = make_window()
    window.store.set_assembly_metadata("R1", "SMT", 2, expected_lcsc="C100")

    if action == "apply":
        window.library.save_part_preferences([("R_0603", "10k", "C200")])
        window.library.save_part_preferences.reset_mock()
    act(action, window, mainwindow, monkeypatch, "C200")

    fp = window.pcbnew.GetBoard().FindFootprintByReference("R1")
    assert fp.field.text == "C200"
    assert window.test_rows["R1"]["lcsc"] == "C200"
    assert window.store.get_part("R1")["stock"] is None
    assert window.store.get_part("R1")["assembly_process"] == ""
    assert window.store.get_part("R1")["component_product_type"] is None
    reopened = mainwindow.Store(window, window.project_path)
    assert reopened.get_part("R1")["lcsc"] == "C200"
    window.start_assembly_enrichment.assert_called_once_with(["R1"])
    assert mainwindow.wx.PostEvent.called or window.recompute_bom_estimate.called
    if action == "apply":
        window.library.save_part_preferences.assert_not_called()
    else:
        window.library.save_part_preferences.assert_called_once_with(
            [("R_0603", "10k", "C200")]
        )


@pytest.mark.parametrize("action", ["picker", "paste", "enter", "apply", "open"])
def test_assignment_caches_missing_catalog_details_once_per_action(
    action: str,
    make_window: Callable[..., Any],
    mainwindow: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catalog misses still assign every matching reference, without repeated reads."""
    window = make_window(
        footprints=[Footprint(lcsc=""), Footprint("R2", lcsc="")],
        part_preferences={("R_0603", "10k"): "C200"},
    )
    window.library.get_part_details.return_value = {}
    if action == "open":
        window.test_rows.clear()
        window.init_store()
    else:
        act(action, window, mainwindow, monkeypatch, "C200")
    window.library.get_part_details.assert_called_once_with("C200")
    assert [row["lcsc"] for row in project_rows(window)] == ["C200", "C200"]
    assert [row["lcsc"] for row in window.test_rows.values()] == ["C200", "C200"]
    assert all(
        fp.field.text == "C200" for fp in window.pcbnew.GetBoard().GetFootprints()
    )
    mainwindow.JLCPCBTools.populate_footprint_list(window)
    window.start_assembly_enrichment.assert_called_once()


@pytest.mark.parametrize("action", ["paste", "enter", "apply"])
def test_selected_deleted_footprint_is_skipped(
    action: str,
    make_window: Callable[..., Any],
    mainwindow: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stale selections must not mutate deleted footprints or prevent live assignments."""
    window = make_window(footprints=[Footprint(), Footprint("R2")])
    del window.pcbnew.GetBoard().footprints["R1"]

    if action == "apply":
        window.library.save_part_preferences([("R_0603", "10k", "C200")])
        window.library.save_part_preferences.reset_mock()
    act(action, window, mainwindow, monkeypatch, "C200")

    assert window.store.get_part("R1") is None
    assert window.store.get_part("R2")["lcsc"] == "C200"
    window.start_assembly_enrichment.assert_called_once_with(["R2"])


@pytest.mark.parametrize(
    ("clipboard", "expected"),
    [
        ("C200６", None),
        ("C２００", None),
        ("https://www.lcsc.com/product-detail/C200.html", "C200"),
        ("LCSC Part C200 in stock", "C200"),
    ],
)
def test_paste_assigns_the_whole_number_or_leaves_everything_as_it_was(
    clipboard: str,
    expected: Optional[str],  # noqa: UP045
    make_window: Callable[..., Any],
    mainwindow: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A number spoiled by a foreign digit is refused, never cut to its prefix.

    "C200６" cut short would be C200, a real part the person never named, and
    the paste would carry it to the footprint, the project database and the
    remembered preference. Refused, it changes nothing, like text that holds
    no part number; a number in a URL or a sentence still pastes.
    """
    window = make_window(part_preferences={("R_0603", "10k"): "C300"})

    act("paste", window, mainwindow, monkeypatch, clipboard_text=clipboard)

    lcsc = expected or "C100"
    fp = window.pcbnew.GetBoard().FindFootprintByReference("R1")
    assert fp.field.text == lcsc
    assert window.test_rows["R1"]["lcsc"] == lcsc
    assert [row["lcsc"] for row in project_rows(window)] == [lcsc]
    reopened = mainwindow.Store(window, window.project_path)
    assert reopened.get_part("R1")["lcsc"] == lcsc
    assert window.library.get_part_preference("R_0603", "10k") == (expected or "C300")
    if expected is None:
        window.library.save_part_preferences.assert_not_called()
        window.start_assembly_enrichment.assert_not_called()


def _seed_enrichment(window: Any) -> None:
    """Give every representation observable values that a failed action must retain."""
    window.store.set_assembly_metadata("R1", "SMT", 1)
    window.store.set_assembly_metadata("R2", "THT", 2)
    window.populate_footprint_list()
    window.populate_footprint_list.reset_mock()


@pytest.mark.parametrize("action", ["picker", "paste", "enter", "apply", "clear"])
def test_later_board_failure_preserves_entire_action_and_emits_no_success(
    make_window: Callable[..., Any],
    mainwindow: Any,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    """A selection is one transaction, including distinct manual Apply groups."""
    window = make_window(
        footprints=[
            Footprint("R1", value="10k", lcsc="C100"),
            Footprint("R2", value="20k", lcsc="C200"),
        ]
    )
    library = window.library
    library.save_part_preferences(
        [("R_0603", "10k", "C777"), ("R_0603", "20k", "C888")]
    )
    _seed_enrichment(window)
    before_board_rows = project_rows(window)
    before_model = deepcopy(window.test_rows)
    before_preferences = library.get_all_part_preferences()
    reject_second_native_update(window)

    act(action, window, mainwindow, monkeypatch)

    assert project_rows(window) == before_board_rows
    assert window.test_rows == before_model
    assert [fp.field.text for fp in window.pcbnew.GetBoard().GetFootprints()] == [
        "C100",
        "C200",
    ]
    assert library.get_all_part_preferences() == before_preferences
    window.partlist_data_model.set_lcsc.assert_not_called()
    window.partlist_data_model.remove_lcsc_number.assert_not_called()
    window.start_assembly_enrichment.assert_not_called()
    mainwindow.wx.PostEvent.assert_not_called()
    assert info_messages(window) == []
    assert "later assignment rejected" in str(window.logger.warning.call_args)


def test_failed_automatic_remembering_keeps_committed_project_choice(
    make_window: Callable[..., Any], mainwindow: Any
) -> None:
    """Shared preference failure must not discard the successful explicit selection."""
    window = make_window(
        footprints=[Footprint("R1", value="10k"), Footprint("R2", value="20k")]
    )
    library = window.library
    _seed_enrichment(window)
    with (
        closing(sqlite3.connect(library.part_preferences_db_file)) as connection,
        connection,
    ):
        connection.execute(
            "CREATE TRIGGER reject_second_preference BEFORE INSERT ON mapping "
            "WHEN NEW.value = '20k' "
            "BEGIN SELECT RAISE(ABORT, 'later preference rejected'); END"
        )

    window.assign_parts(
        SimpleNamespace(references=["R1", "R2"], lcsc="C999", type="Basic", stock=99)
    )

    assert [(row["lcsc"], row["stock"]) for row in project_rows(window)] == [
        ("C999", None),
        ("C999", None),
    ]
    assert all(row["assembly_process"] == "" for row in project_rows(window))
    assert all(row["component_product_type"] is None for row in project_rows(window))
    assert all(
        fp.field.text == "C999" for fp in window.pcbnew.GetBoard().GetFootprints()
    )
    assert all(row["lcsc"] == "C999" for row in window.test_rows.values())
    assert library.get_all_part_preferences() == []
    window.start_assembly_enrichment.assert_called_once_with(["R1", "R2"])
    mainwindow.wx.PostEvent.assert_called_once()
    assert info_messages(window) == []
    assert "later preference rejected" in str(window.logger.warning.call_args)


@pytest.mark.parametrize("automatic", [False, True], ids=["manual-save", "picker"])
def test_success_log_counts_distinct_changed_preferences_and_skips_noop(
    make_window: Callable[..., Any], automatic: bool
) -> None:
    """Several references sharing a key are one changed preference in the log."""
    window = make_window(
        footprints=[
            Footprint("R1", value="10k", lcsc="C999"),
            Footprint("R2", value="10k", lcsc="C999"),
            Footprint("R3", value="20k", lcsc="C999"),
            Footprint("R4", value="30k", lcsc="C999"),
        ]
    )
    library = window.library
    library.save_part_preferences(
        [("R_0603", "10k", "C100"), ("R_0603", "20k", "C999")]
    )

    for _attempt in range(2):
        if automatic:
            window.assign_parts(
                SimpleNamespace(
                    references=["R1", "R2", "R3", "R4"],
                    lcsc="C999",
                    type="Basic",
                    stock=99,
                )
            )
        else:
            window.save_selected_part_preferences()

    assert library.get_all_part_preferences() == [
        ["R_0603", "10k", "C999"],
        ["R_0603", "20k", "C999"],
        ["R_0603", "30k", "C999"],
    ]
    messages = info_messages(window)
    assert len(messages) == 1
    assert messages[0].startswith("Saved 2 part preference(s).")
    if automatic:
        assert "Remember my part preferences" in messages[0]
        assert "Settings > Part preferences" in messages[0]


@pytest.mark.parametrize("action", ["picker", "paste", "enter", "apply"])
def test_optional_enrichment_read_failure_keeps_accepted_assignment_and_notifies(
    make_window: Callable[..., Any],
    mainwindow: Any,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    """Post-commit metadata lookup failure must not misreport or interrupt the choice."""
    window = make_window(
        footprints=[
            Footprint("R1", value="10k", lcsc="C100"),
            Footprint("R2", value="20k", lcsc="C200"),
        ]
    )
    library = window.library
    library.save_part_preferences(
        [("R_0603", "10k", "C777"), ("R_0603", "20k", "C888")]
    )
    _seed_enrichment(window)
    window.start_assembly_enrichment = MethodType(
        mainwindow.JLCPCBTools.start_assembly_enrichment, window
    )
    monkeypatch.setattr(
        window.store,
        "get_assembly_enrichment_targets",
        MagicMock(side_effect=sqlite3.OperationalError("metadata lookup unavailable")),
    )

    act(action, window, mainwindow, monkeypatch)

    expected = ["C999", "C999"] if action != "apply" else ["C777", "C888"]
    assert [row["lcsc"] for row in project_rows(window)] == expected
    assert [
        fp.field.text for fp in window.pcbnew.GetBoard().GetFootprints()
    ] == expected
    assert [window.test_rows[ref]["lcsc"] for ref in ("R1", "R2")] == expected
    assert library.get_all_part_preferences() == [
        ["R_0603", "10k", expected[0]],
        ["R_0603", "20k", expected[1]],
    ]
    mainwindow.wx.PostEvent.assert_called_once()
    warnings = [str(call) for call in window.logger.warning.call_args_list]
    assert len(warnings) == 1
    assert "enrichment" in warnings[0].lower()
    assert "metadata lookup unavailable" in warnings[0]
    assert "Unable to apply" not in warnings[0]
    assert not window.assembly_lookup.pending
    assert not window.assembly_lookup.errors
    window.partlist_data_model.set_enrichment_status.assert_not_called()


def test_manual_save_rolls_back_all_preferences_when_a_later_key_fails(
    make_window: Callable[..., Any],
) -> None:
    """One explicit save action must not leave half of its global changes saved."""
    window = make_window(
        footprints=[
            Footprint("R1", value="10k", lcsc="C100"),
            Footprint("R2", value="20k", lcsc="C200"),
        ]
    )
    with closing(sqlite3.connect(window.library.part_preferences_db_file)) as db, db:
        db.execute(
            "CREATE TRIGGER reject_second_preference BEFORE INSERT ON mapping "
            "WHEN NEW.value = '20k' "
            "BEGIN SELECT RAISE(ABORT, 'second preference rejected'); END"
        )

    window.save_selected_part_preferences()

    assert window.library.get_all_part_preferences() == []
    assert window.store.get_part("R1")["lcsc"] == "C100"
    assert window.store.get_part("R2")["lcsc"] == "C200"
    window.logger.warning.assert_called()

    assert info_messages(window) == []


def test_auto_fill_rolls_back_all_groups_and_keeps_window_usable(
    make_window: Callable[..., Any],
) -> None:
    """A later native write failure must roll back the complete opening's fill."""
    window = make_window(
        footprints=[
            Footprint("R1", value="10k", lcsc=""),
            Footprint("R2", value="20k", lcsc=""),
        ],
        part_preferences={("R_0603", "10k"): "C100", ("R_0603", "20k"): "C200"},
    )
    before = project_rows(window)
    reject_second_native_update(window)

    window.init_store()

    assert project_rows(window) == before
    assert all(not fp.field.text for fp in window.pcbnew.GetBoard().GetFootprints())
    assert all(not part["lcsc"] for part in window.test_rows.values())
    window.populate_footprint_list.assert_called_once()
    window.logger.warning.assert_called()

    assert info_messages(window) == []


def test_project_database_unavailable_at_startup_keeps_settings_reachable(
    make_window: Callable[..., Any], mainwindow: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failure before preference lookup must not abort the already-created window."""
    window = make_window()

    def unavailable_store(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(mainwindow, "Store", unavailable_store)
    window.init_store()

    assert window.store is None
    assert window.test_rows == {}
    assert window.upper_toolbar.enabled[mainwindow.ID_GENERATE] is False
    assert window.upper_toolbar.enabled.get(mainwindow.ID_SETTINGS, True) is True
    window.footprint_list.Enable.assert_called_with(False)
    window.right_toolbar.Enable.assert_called_with(False)
    assert (
        "Settings remains available"
        in window.project_storage_status.SetLabel.call_args.args[0]
    )
    window.logger.warning.assert_called()


def test_library_bootstrap_failure_disables_dependent_tools_until_recovery(
    make_window: Callable[..., Any], mainwindow: Any
) -> None:
    """Settings remains available when even the Library object cannot be created."""
    window = make_window()
    available_library = window.library
    window.library = None
    window._set_project_storage_error(OSError("library data path is not a directory"))
    for tool in (
        mainwindow.ID_GENERATE,
        mainwindow.ID_DOWNLOAD,
        mainwindow.ID_PART_PREFERENCES,
        mainwindow.ID_CORRECTIONS,
    ):
        assert window.upper_toolbar.enabled.get(tool, True) is False
    assert window.upper_toolbar.enabled.get(mainwindow.ID_SETTINGS, True) is True

    window.library = available_library
    window.init_store()
    assert all(window.upper_toolbar.enabled.values())


def test_clear_keeps_native_selection_array_alive_during_model_updates(
    make_window: Callable[..., Any],
) -> None:
    """Wx selection items borrow their native storage from the returned array."""

    class Selections:
        """Invalidate borrowed item handles when their native array is released."""

        def __iter__(self) -> Any:
            yield Item(self, "R1")
            yield Item(self, "R2")

    class Item:
        """Retain only a weak reference, as wx wrappers do for selection entries."""

        def __init__(self, owner: Selections, reference: str) -> None:
            self.owner = weakref.ref(owner)
            self.reference = reference

        def get_reference(self) -> str:
            """Refuse to dereference a native item whose owner was freed."""
            assert self.owner() is not None, "Native selection array was released"
            return self.reference

    window = make_window(footprints=[Footprint("R1"), Footprint("R2")])
    window.footprint_list.GetSelections.side_effect = Selections
    window.partlist_data_model.get_reference.side_effect = (
        lambda item: item.get_reference()
    )
    window.partlist_data_model.get_lcsc.side_effect = lambda item: window.test_rows[
        item.get_reference()
    ]["lcsc"]
    remove_row = window.partlist_data_model.remove_lcsc_number.side_effect
    window.partlist_data_model.remove_lcsc_number.side_effect = lambda item: remove_row(
        item.get_reference()
    )
    window.remove_lcsc_number()
    assert all(part["lcsc"] == "" for part in window.store.read_all())
    assert all(fp.field.text == "" for fp in window.pcbnew.GetBoard().GetFootprints())
    assert all(part["lcsc"] == "" for part in window.test_rows.values())


@pytest.mark.parametrize(
    "fields",
    [
        {"JLCPCB": "C100"},
        {"LCSC": "C100", "JLCPCB": "C101"},
        {"LCSC": "", "JLCPCB": "C101"},
    ],
)
def test_explicit_assignment_and_clear_keep_all_aliases_consistent(
    make_window: Callable[..., Any], fields: dict[str, str]
) -> None:
    """C-number assignments can be changed and cleared without leaving a hidden alias."""
    footprint = Footprint(fields=fields)
    window = make_window(footprints=[footprint])
    window.settings["part_preferences"] = {"fill_empty_lcsc_assignments_on_open": False}

    for lcsc in ("C123", "C456"):
        window.assign_parts(
            SimpleNamespace(references=["R1"], lcsc=lcsc, type="Basic", stock=27)
        )
        assert {
            name: field.text for name, field in footprint.fields.items()
        } == dict.fromkeys(fields, lcsc)
        assert window.store.get_part("R1")["lcsc"] == lcsc

    window.remove_lcsc_number()
    assert {
        name: field.text for name, field in footprint.fields.items()
    } == dict.fromkeys(fields, "")
    window.init_store()
    reopened = make_window(board=window.pcbnew.GetBoard(), settings=window.settings)
    reopened.init_store()
    assert reopened.store.get_part("R1")["lcsc"] == ""
    assert window.test_rows["R1"]["lcsc"] == ""


@pytest.mark.parametrize("alias", ["LCSC", "JLC_PN", "LCSC P/N", "JLCPCB Part #", ""])
def test_assignment_preserves_other_supplier_fields_when_assigning_and_clearing(
    make_window: Callable[..., Any], alias: str
) -> None:
    """Explicit part choices must not corrupt placement offsets or supplier URLs."""
    metadata = {
        "JLCPCB Rotation Offset": "90",
        "JLCPCB Position Offset": "0, 0.2",
        "JLCPCB Layer Override": "bottom",
        "LCSC URL": "https://example.test/component",
        "JLCPCB empty metadata": "",
        "LCSC custom code": "C998",
        "JLCPCB Customer ID": "C999",
    }
    footprint = Footprint(fields={**({alias: "C100"} if alias else {}), **metadata})
    window = make_window(
        footprints=[footprint],
        settings={"part_preferences": {"fill_empty_lcsc_assignments_on_open": False}},
    )
    for lcsc in ("C123", "C456"):
        window.assign_parts(
            SimpleNamespace(references=["R1"], lcsc=lcsc, type="Basic", stock=27)
        )
        assert {name: field.text for name, field in footprint.fields.items()} == {
            alias or "LCSC": lcsc,
            **metadata,
        }
        window = make_window(board=window.pcbnew.GetBoard(), settings=window.settings)
        window.init_store()
        assert window.store.get_part("R1")["lcsc"] == lcsc
    window.remove_lcsc_number()
    assert {name: field.text for name, field in footprint.fields.items()} == {
        alias or "LCSC": "",
        **metadata,
    }
    window.init_store()
    assert window.store.get_part("R1")["lcsc"] == ""


def test_an_assignment_that_names_no_part_is_skipped_and_the_rest_applied(
    make_window: Callable[..., Any],
) -> None:
    """One unusable number does not abandon the action, and it is reported.

    Assignments arrive as strings from the part selector, the clipboard, the
    Enter LCSC prompt and saved preferences, so the boundary parses them. A
    value naming no part is skipped the way a reference the board no longer
    has is skipped, rather than failing the board edit and the whole action
    with it. The numbers that do name a part are written canonically.
    """
    window = make_window(footprints=[Footprint(), Footprint("R2")])

    assigned = window._apply_lcsc_assignments({"R1": "10k resistor", "R2": " c200 "})

    assert assigned == ["R2"]
    board = window.pcbnew.GetBoard()
    assert window.store.get_part("R1")["lcsc"] == "C100"
    assert board.FindFootprintByReference("R1").field.text == "C100"
    assert window.store.get_part("R2")["lcsc"] == "C200"
    assert board.FindFootprintByReference("R2").field.text == "C200"
    assert [
        str(call.args[0]) % call.args[1:]
        for call in window.logger.warning.call_args_list
    ] == ["Skipped R1: '10k resistor' does not name an LCSC part."]


def test_details_supplied_under_another_spelling_need_no_lookup(
    make_window: Callable[..., Any],
) -> None:
    """A caller's details count for the part they name, however it spelled it."""
    window = make_window()
    window.library.get_part_details.side_effect = AssertionError("catalog read")

    assigned = window._apply_lcsc_assignments(
        {"R1": "C200"}, details={" c200 ": {"type": "Extended", "stock": 5}}
    )

    assert assigned == ["R1"]
    window.library.get_part_details.assert_not_called()
    assert window.pcbnew.GetBoard().FindFootprintByReference("R1").field.text == "C200"
    assert window.test_rows["R1"]["lcsc"] == "C200"
    assert (window.test_rows["R1"]["type"], window.test_rows["R1"]["stock"]) == (
        "Extended",
        5,
    )


def test_two_spellings_of_one_part_share_one_lookup_and_persist_canonically(
    make_window: Callable[..., Any], mainwindow: Any
) -> None:
    """Equivalent spellings in one action are one part: one read, one stored form."""
    window = make_window(footprints=[Footprint(lcsc=""), Footprint("R2", lcsc="")])

    assigned = window._apply_lcsc_assignments({"R1": " c200 ", "R2": "C200"})

    assert assigned == ["R1", "R2"]
    window.library.get_part_details.assert_called_once_with("C200")
    board = window.pcbnew.GetBoard()
    assert [fp.field.text for fp in board.GetFootprints()] == ["C200", "C200"]
    reopened = mainwindow.Store(window, window.project_path)
    assert [reopened.get_part(ref)["lcsc"] for ref in ("R1", "R2")] == ["C200", "C200"]


def test_the_catalog_cache_refuses_a_key_that_is_not_a_part(
    make_window: Callable[..., Any],
) -> None:
    """A string key would be written and never read, so it fails where it is made."""
    window = make_window()
    window._invalidate_catalog_details()

    with pytest.raises(TypeError, match="Lcsc"):
        window._catalog_details["C200"] = {}
    with pytest.raises(TypeError, match="Lcsc"):
        _ = "C200" in window._catalog_details


def test_opening_reads_saved_supplier_facts_from_global_db(
    make_window: Callable[..., Any], mainwindow: Any, tmp_path: Any
) -> None:
    """A board opened again starts with its saved classes and targets none."""
    path = tmp_path / "global.db"
    mainwindow.AssemblyMetadataCache(str(path)).merge(
        "C100", "SMT", 2, least_number=5, loss_number=0
    )
    window = make_window(footprints=[Footprint(lcsc="C100")])
    assert window.store.get_part("R1")["component_product_type"] is None
    window.library.global_db_file = str(path)

    window.init_store()

    part = window.store.get_part("R1")
    assert (part["assembly_process"], part["component_product_type"]) == ("SMT", 2)
    assert window.store.get_assembly_enrichment_targets() == {}
    window.store.cache_lcsc_metadata("C200", "THT", 0)
    assert mainwindow.AssemblyMetadataCache(str(path)).get("C200") == ("THT", 0)


@pytest.mark.parametrize("library", ["none", "unset", "empty", "not text"])
def test_without_a_global_db_path_facts_stay_in_memory(
    make_window: Callable[..., Any], tmp_path: Any, library: str
) -> None:
    """A window with no usable database path behaves as before facts were saved."""
    window = make_window(footprints=[Footprint(lcsc="C100")])
    if library == "none":
        window.library = None
    elif library == "empty":
        window.library.global_db_file = " "
    elif library == "not text":
        window.library.global_db_file = MagicMock()
    before = sorted(tmp_path.iterdir())

    cache = window._assembly_metadata_cache()
    cache.merge("C100", "SMT", 2)

    assert cache.get("C100") == ("SMT", 2)
    assert sorted(tmp_path.iterdir()) == before


def test_variant_boards_open_with_the_same_saved_facts(
    make_window: Callable[..., Any],
    mainwindow: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """init_store hands a design-variant board's store the global.db cache too."""
    path = tmp_path / "global.db"
    mainwindow.AssemblyMetadataCache(str(path)).merge("C100", "SMT", 2)
    window = make_window(footprints=[Footprint(lcsc="C100")])
    window.library.global_db_file = str(path)
    window._variant_mode = True
    package = mainwindow.__name__.rsplit(".", 1)[0]
    variant_store = importlib.import_module(f"{package}.variant.store")
    received = []

    def capture(*_args: object, assembly_metadata: Any = None) -> None:
        received.append(assembly_metadata)
        raise ValueError("stop before the variant controller is built")

    monkeypatch.setattr(variant_store, "VariantStore", capture)

    window.init_store()

    assert [cache.get("C100") for cache in received] == [("SMT", 2)]
    assert window.store is None


def test_switching_data_folder_moves_the_store_to_its_saved_facts(
    make_window: Callable[..., Any],
    mainwindow: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """A data folder chosen in Settings serves its own facts before the repaint."""
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    mainwindow.AssemblyMetadataCache(str(new / "global.db")).merge("C100", "THT", 0)
    window = make_window(footprints=[Footprint(lcsc="C100")])
    window.library.global_db_file = str(old / "global.db")
    window.init_store()
    window.store.cache_lcsc_metadata("C100", "SMT", 2)
    cache = window.store.assembly_metadata
    window._rebind_assembly_metadata()
    assert window.store.assembly_metadata is cache

    def refresh() -> bool:
        window.library.global_db_file = str(new / "global.db")
        return True

    seen = []
    monkeypatch.setattr(
        window.library, "refresh_library_config", refresh, raising=False
    )
    monkeypatch.setattr(
        window,
        "_publish_catalog",
        lambda: seen.append(window.store.get_part("R1")["component_product_type"]),
    )
    window.library.state = mainwindow.LibraryState.INITIALIZED

    window._apply_library_settings()

    assert seen == [0]
    window.store.cache_lcsc_metadata("C200", "SMT", 2)
    assert mainwindow.AssemblyMetadataCache(str(new / "global.db")).get("C200") == (
        "SMT",
        2,
    )
    assert mainwindow.AssemblyMetadataCache(str(old / "global.db")).get("C200") == (
        "",
        None,
    )


def test_an_assignment_shows_the_parts_cached_assembly_facts_at_once(
    make_window: Callable[..., Any],
) -> None:
    """A number whose supplier facts are cached is shown with them, unasked.

    The window reads the row from its own store once the edit lands, so the
    application layer never reaches the store or the window.
    """
    window = make_window(
        footprints=[Footprint("R1", lcsc="C100"), Footprint("R2", lcsc="C200")]
    )
    assert window.store.set_assembly_metadata("R2", "SMT", 2)

    window.assign_parts(
        SimpleNamespace(references=["R1"], lcsc="C200", type="Basic", stock=27)
    )

    (call,) = [
        call
        for call in window.partlist_data_model.set_assembly_metadata.call_args_list
        if call.args[0] == "R1"
    ]
    part = call.args[1]
    assert (part["lcsc"], part["assembly_process"], part["component_product_type"]) == (
        "C200",
        "SMT",
        2,
    )
    assert call.kwargs == {"pending": False}

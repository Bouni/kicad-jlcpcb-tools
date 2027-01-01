"""Exercise stock concern through real model constructors and window handlers."""

from collections.abc import Iterator
import json
from pathlib import Path
import sqlite3
import types
from typing import Any, Optional
from unittest.mock import MagicMock

import pytest

from bom_estimation.assembly_mode import classify_component_product_type

from . import swig_doubles
from .stock_test_support import stock_modules
from .test_settings_defaults import plugin_dir, shipped_defaults
from .test_settings_dialog import _dialog, _fire, _settings, _wx
from .test_stock_concern import CellAttr, part
from .wx_harness import (
    attach_session,
    load_mainwindow,
    load_siblings,
    module,
    swig_backend,
    wx_stubs,
)


class Footprint(swig_doubles.Footprint):
    """Live footprint whose assignment, BOM and DNP state really change."""

    def __init__(
        self,
        lcsc: str = "C1",
        *,
        bom: bool = False,
        pos: bool = False,
        dnp: bool = False,
        reference: str = "R1",
    ) -> None:
        super().__init__(
            reference,
            fields={"LCSC": lcsc},
            attributes=(int(bom) << 3) | (int(pos) << 2),
            dnp=dnp,
        )

    @property
    def lcsc(self) -> str:
        """Return the current assignment."""
        return self.fields["LCSC"].text

    @lcsc.setter
    def lcsc(self, value: str) -> None:
        """Change the assignment as a PCB edit would."""
        self.fields["LCSC"].text = value


class Board(swig_doubles.Board):
    """The window's live footprints, by reference."""

    def __init__(self, footprints: dict[str, Footprint]) -> None:
        super().__init__(filename="")
        self.live = footprints

    def GetFootprints(self) -> list[Footprint]:
        """Return the live footprints."""
        return list(self.live.values())

    def FindFootprintByReference(self, reference: str) -> Optional[Footprint]:  # noqa: UP045
        """Return the footprint with this reference."""
        return self.live.get(reference)


class Store:
    """Read component state from live footprints and retain static supplier facts."""

    def __init__(self, records: list[dict[str, Any]], board: Any) -> None:
        self.parts = {record["reference"]: dict(record) for record in records}
        self.board = board
        self._assembly_metadata: dict[str, dict[str, Any]] = {}
        # The window compares this cache's path when Settings moves the data
        # folder; the fixture keeps its facts in memory, so it reports none.
        self.assembly_metadata = types.SimpleNamespace(path=None)
        for record in records:
            self.cache_lcsc_metadata(
                record["lcsc"],
                record.get("assembly_process"),
                record.get("component_product_type"),
            )

    def cache_lcsc_metadata(
        self,
        lcsc: str,
        assembly_process: Optional[str],
        component_product_type: object,
        *,
        least_number: object = None,
        loss_number: object = None,
    ) -> None:
        """Keep supplier responses keyed by code even if assignments have changed."""
        code = lcsc.strip().upper()
        if not code:
            return
        metadata = self._assembly_metadata.setdefault(code, {})
        if assembly_process:
            metadata["assembly_process"] = assembly_process
        classification = classify_component_product_type(component_product_type)
        if classification is not None:
            metadata["component_product_type"] = int(classification)
        if least_number is not None:
            metadata["least_number"] = least_number
        if loss_number is not None:
            metadata["loss_number"] = loss_number

    def read_all(self) -> list[dict[str, Any]]:
        """Join fixture metadata to live component assignments and assembly flags."""
        return [
            record
            for reference in self.parts
            if (record := self.get_part(reference)) is not None
        ]

    def rows(self, _snapshot: Any) -> list[dict[str, Any]]:
        """Return the rows of the board read the window passes; it is the live board."""
        return self.read_all()

    def get_part(self, reference: str) -> Optional[dict[str, Any]]:
        """Observe native edits and removals without a second mapping authority."""
        record = self.parts.get(reference)
        footprint = self.board.FindFootprintByReference(reference)
        if record is None or footprint is None:
            return None
        code = footprint.lcsc.strip().upper()
        metadata = self._assembly_metadata.get(code, {})
        return {
            **record,
            "key": footprint.uuid,
            "lcsc": code,
            "stock": None,
            "assembly_process": metadata.get("assembly_process", ""),
            "component_product_type": metadata.get("component_product_type"),
            "least_number": metadata.get("least_number"),
            "loss_number": metadata.get("loss_number"),
            "exclude_from_bom": bool(footprint.GetAttributes() & (1 << 3)),
            "exclude_from_pos": bool(footprint.GetAttributes() & (1 << 2)),
            "is_dnp": footprint.IsDNP(),
            "side": "bottom" if footprint.IsFlipped() else "top",
        }


@pytest.fixture
def workflow() -> Iterator[types.SimpleNamespace]:
    """Supply real window handlers and models with a controllable event queue."""
    with stock_modules() as models:
        posted: list[tuple[Any, Any]] = []
        idle: list[Any] = []
        wx = wx_stubs(
            Frame=type("Frame", (), {}),
            NewIdRef=lambda: 1,
            PostEvent=lambda window, event: posted.append((window, event)),
            CallAfter=lambda callback: idle.append(callback),
        )
        mainwindow = load_mainwindow("stock_concern_controller_tests", wx=wx)

        def make_window(
            records: list[dict[str, Any]],
            stock: dict[str, object],
            live: Optional[dict[str, Footprint]] = None,
        ) -> Any:
            """Initialize the state surface consumed by actual window workflows."""
            window = attach_session(object.__new__(mainwindow.JLCPCBTools))
            window.settings = {"part_preferences": {"remember_lcsc_assignments": False}}
            window.bom_estimator_board_count = 5
            window.footprints = (
                live
                if live is not None
                else {
                    record["reference"]: Footprint(
                        record["lcsc"],
                        bom=bool(record["exclude_from_bom"]),
                        pos=bool(record["exclude_from_pos"]),
                        dnp=bool(record["is_dnp"]),
                        reference=record["reference"],
                    )
                    for record in records
                }
            )
            for reference, footprint in window.footprints.items():
                footprint.reference = reference
                footprint.uuid = f"footprint-{reference}"
            board = Board(window.footprints)
            window.store = Store(records, board)
            window.pcbnew = swig_doubles.editor(board)
            window.session.backend = swig_backend(
                mainwindow, window.pcbnew, lock=window.session.lock
            )
            window.partlist_data_model = models.datamodel.PartListDataModel(1.0)
            window.library = MagicMock()
            window.library.is_download_running.return_value = False
            window.library.state = mainwindow.LibraryState.INITIALIZED
            window.library.get_parts_db_info.return_value = None
            window.SetTitle = MagicMock()
            window._part_preferences_applied_on_open = True
            window.library.get_part_details.side_effect = lambda lcsc: {
                "stock": stock.get(lcsc),
                "type": "Basic",
            }
            window.library.read_correction_data.return_value = types.SimpleNamespace(
                corrections=()
            )
            window.update_correction_status = MagicMock()
            window.get_correction = MagicMock(return_value="0")
            window._get_enrichment_status_label = MagicMock(return_value="")
            window.start_assembly_enrichment = MagicMock()
            window.logger = MagicMock()
            window.assembly_lookup = mainwindow.AssemblyMetadataLookup(
                window._apply_assembly_metadata,
                window._refresh_bom_after_enrichment_update,
                window.logger.warning,
            )
            window.recompute_bom_estimate = MagicMock()
            window.footprint_list = MagicMock()
            window.footprint_list.GetSelections.return_value = []
            window._bom_recompute_scheduled = False
            window.hide_bom_parts = False
            window.hide_pos_parts = False
            window.save_settings = MagicMock()
            return window

        def drain() -> None:
            """Deliver posted BOM events before executing deferred UI callbacks."""
            while posted:
                window, event = posted.pop(0)
                window.on_bom_data_changed(event)
            while idle:
                idle.pop(0)()

        yield types.SimpleNamespace(
            make_window=make_window,
            drain=drain,
            posted=posted,
            idle=idle,
            mainwindow=mainwindow,
            models=models,
        )


def test_populate_and_filtered_reopen_use_all_live_bom_demand(
    workflow: types.SimpleNamespace,
) -> None:
    """Hidden POS rows count, while live BOM/DNP exclusions and deletion do not."""
    records = [
        part("R1"),
        part("R2", exclude_from_pos=True),
        part("R3"),
        part("R4"),
        part("REMOVED"),
    ]
    live = {
        "R1": Footprint(),
        "R2": Footprint(pos=True),
        "R3": Footprint(bom=True),
        "R4": Footprint(dnp=True),
    }
    window = workflow.make_window(records, {"C1": 95}, live)
    window.hide_pos_parts = True
    window.populate_footprint_list()
    workflow.drain()
    assert {row[0] for row in window.partlist_data_model.data} == {"R1", "R3", "R4"}
    assert window.partlist_data_model.stock_concern_refs == {"R1", "R2"}
    window.hide_pos_parts = False
    window.populate_footprint_list()
    workflow.drain()
    assert window.partlist_data_model.stock_concern_refs == {"R1", "R2"}
    assert {row[0] for row in window.partlist_data_model.data} == {
        "R1",
        "R2",
        "R3",
        "R4",
    }


def test_an_excluded_logo_hides_no_stock_concern_of_its_references_part(
    workflow: types.SimpleNamespace,
) -> None:
    """A lookup by reference would find the logo first, and take its flags."""
    logo = Footprint("", bom=True, pos=True)
    live = {"R1": logo, "jack": Footprint()}
    window = workflow.make_window([part("R1")], {"C1": 0}, live)
    logo.pads = []
    live["jack"].reference = "R1"
    window.store.rows = lambda _snapshot: [part("R1", key="jack", side="top")]
    window.populate_footprint_list()
    workflow.drain()
    assert window.partlist_data_model.stock_concern_refs == {"R1"}


def test_assignment_and_removal_update_old_and_new_siblings(
    workflow: types.SimpleNamespace,
) -> None:
    """Moving one part clears its old group and flags the new group's sibling."""
    records = [part("R1"), part("R2"), part("R3", "C2")]
    window = workflow.make_window(records, {"C1": 75, "C2": 75})
    window.populate_footprint_list()
    workflow.drain()
    assert window.partlist_data_model.stock_concern_refs == {"R1", "R2"}

    window.assign_parts(
        types.SimpleNamespace(lcsc="C2", stock="75", type="Basic", references=["R2"])
    )
    workflow.drain()
    assert window.store.get_part("R2")["lcsc"] == "C2"
    assert window.footprints["R2"].lcsc == "C2"
    assert window.partlist_data_model.stock_concern_refs == {"R2", "R3"}

    window.footprint_list.GetSelections.return_value = [
        window.partlist_data_model.data[1]
    ]
    window.remove_lcsc_number()
    workflow.drain()
    assert window.store.get_part("R2")["lcsc"] == ""
    assert window.partlist_data_model.stock_concern_refs == set()


@pytest.mark.parametrize("action", ["assignment", "removal"])
def test_failed_assignment_transaction_preserves_existing_concerns(
    workflow: types.SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    """A failed write cannot mutate rows, live assignments or concern state."""
    window = workflow.make_window([part("R1"), part("R2")], {"C1": 75, "C2": 500})
    window.populate_footprint_list()
    workflow.drain()
    footprint = window.footprints["R2"]
    set_field = footprint.SetField
    failed = False

    def reject_assignment(name: str, value: str) -> None:
        """Reject a native write once while permitting the edit batch to roll back."""
        nonlocal failed
        if not failed:
            failed = True
            raise RuntimeError("assignment write failed")
        set_field(name, value)

    monkeypatch.setattr(footprint, "SetField", reject_assignment)
    if action == "assignment":
        window.assign_parts(
            types.SimpleNamespace(
                lcsc="C2", stock="500", type="Basic", references=["R2"]
            )
        )
    else:
        window.footprint_list.GetSelections.return_value = [
            window.partlist_data_model.data[1]
        ]
        window.remove_lcsc_number()
    assert workflow.posted == []
    assert window.store.get_part("R2")["lcsc"] == "C1"
    assert window.footprints["R2"].lcsc == "C1"
    assert window.partlist_data_model.data[1][3] == "C1"
    assert window.partlist_data_model.stock_concern_refs == {"R1", "R2"}


def test_bom_and_pos_toggle_events_recalculate_current_board_demand(
    workflow: types.SimpleNamespace,
) -> None:
    """BOM changes count; POS-only changes leave the required stock unchanged."""
    window = workflow.make_window([part("R1"), part("R2")], {"C1": 75})
    window.populate_footprint_list()
    workflow.drain()
    window.footprint_list.GetSelections.return_value = [
        window.partlist_data_model.data[1]
    ]
    window.toggle_pos()
    workflow.drain()
    assert window.partlist_data_model.stock_concern_refs == {"R1", "R2"}
    window.toggle_bom()
    workflow.drain()
    assert window.partlist_data_model.stock_concern_refs == set()
    window.toggle_bom()
    workflow.drain()
    assert window.partlist_data_model.stock_concern_refs == {"R1", "R2"}


def test_empty_board_clears_stale_concerns(
    workflow: types.SimpleNamespace,
) -> None:
    """Rebuilding an emptied board removes concerns for deleted footprints."""
    stock = {"C1": 49}
    window = workflow.make_window([part("R1")], stock)
    window.populate_footprint_list()
    workflow.drain()
    assert window.partlist_data_model.stock_concern_refs == {"R1"}
    window.footprints.clear()
    window.populate_footprint_list()
    workflow.drain()
    assert window.partlist_data_model.stock_concern_refs == set()


def test_event_burst_coalesces_and_catalog_lookup_is_once_per_group(
    workflow: types.SimpleNamespace,
) -> None:
    """A single deferred recompute reuses warmed quantities for matching LCSC."""
    window = workflow.make_window([part("R1"), part("R2")], {"C1": 75})
    window.populate_footprint_list()
    workflow.drain()
    window.library.get_part_details.reset_mock()
    window.recompute_bom_estimate.reset_mock()
    window.on_bom_data_changed(None)
    window.on_bom_data_changed(None)
    assert len(workflow.idle) == 1
    workflow.drain()
    window.library.get_part_details.assert_not_called()
    window.recompute_bom_estimate.assert_called_once()


@pytest.mark.parametrize("source", ["store", "catalog"])
def test_failed_recompute_keeps_unknown_stock_risky_and_retry_available(
    workflow: types.SimpleNamespace,
    source: str,
) -> None:
    """Unknown availability warns; a failed project read clears stale reference marks."""
    window = workflow.make_window([part("R1")], {"C1": 49})
    window.populate_footprint_list()
    workflow.drain()
    assert window.partlist_data_model.stock_concern_refs == {"R1"}
    if source == "store":
        original = window.store.read_all
        window.store.read_all = MagicMock(
            side_effect=sqlite3.OperationalError("read failed")
        )
    else:
        window._invalidate_catalog_details()
        original = window.library.get_part_details.side_effect
        window.library.get_part_details.side_effect = sqlite3.OperationalError(
            "read failed"
        )
    window.on_bom_data_changed(None)
    workflow.drain()
    assert window.partlist_data_model.stock_concern_refs == (
        {"R1"} if source == "catalog" else set()
    )
    assert window._bom_recompute_scheduled is False
    if source == "store":
        window.store.read_all = original
    else:
        window.library.get_part_details.side_effect = original
    window.on_bom_data_changed(None)
    workflow.drain()
    assert window.partlist_data_model.stock_concern_refs == {"R1"}


def test_setting_toggle_immediately_clears_and_restores_stock_style(
    workflow: types.SimpleNamespace,
) -> None:
    """Disabling the option repaints the stock cell; reenabling recalculates it."""
    window = workflow.make_window([part("R1")], {"C1": 49})
    window.populate_footprint_list()
    workflow.drain()
    column = window.partlist_data_model.columns["STOCK_COL"]
    for enabled in (False, True):
        window.update_settings(
            types.SimpleNamespace(
                section="highlighting", setting="stock_concern", value=enabled
            )
        )
        workflow.drain()
        attr = CellAttr()
        assert (
            window.partlist_data_model.GetAttr(
                window.partlist_data_model.data[0], column, attr
            )
            is enabled
        )
        assert window.settings["highlighting"]["stock_concern"] is enabled


@pytest.mark.parametrize("saved", [None, False, True])
def test_stock_concern_default_and_saved_setting_survive_reopening(
    workflow: types.SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    saved: Optional[bool],
) -> None:
    """Old files gain enabled concern, while each explicit choice survives reload."""
    mainwindow = workflow.mainwindow
    monkeypatch.setattr(mainwindow, "PLUGIN_PATH", str(tmp_path))
    plugin_dir(tmp_path, shipped_defaults())
    path = tmp_path / "settings.json"
    settings = {"highlighting": {"matches": False}, "custom": "retained"}
    if saved is not None:
        settings["highlighting"]["stock_concern"] = saved
    path.write_text(json.dumps(settings), encoding="utf-8")
    expected = saved if saved is not None else True
    for _ in range(2):
        window = workflow.make_window([part("R1")], {"C1": 49})
        del window.save_settings
        window.load_settings()
        window.populate_footprint_list()
        workflow.drain()
        assert window.settings["highlighting"]["stock_concern"] is expected
        assert window.settings["highlighting"]["matches"] is False
        assert window.settings["custom"] == "retained"
        assert bool(window.partlist_data_model.stock_concern_refs) is expected
    assert (
        json.loads(path.read_text(encoding="utf-8"))["highlighting"]["stock_concern"]
        is expected
    )


@pytest.mark.parametrize("enabled", [False, True])
def test_real_settings_constructor_and_checkbox_event(enabled: bool) -> None:
    """The independently labeled setting loads and dispatches its own boolean."""
    settings = _settings(True)
    settings["highlighting"]["stock_concern"] = enabled
    dialog = _dialog(settings)
    control = dialog.stock_concern_setting
    assert control.GetLabel() == "Highlight stock concern"
    assert control.GetValue() is enabled
    control.SetValue(not enabled)
    events = _fire(control)
    assert [(event.section, event.setting, event.value) for event in events] == [
        ("highlighting", "stock_concern", not enabled)
    ]


def test_real_settings_constructor_defaults_missing_concern_to_enabled() -> None:
    """Opening pre-feature settings shows the enabled default without an event."""
    settings = _settings(True)
    settings["highlighting"].pop("stock_concern", None)
    before = len(_wx.posted_events)
    dialog = _dialog(settings)
    assert dialog.stock_concern_setting.GetValue() is True
    assert len(_wx.posted_events) == before


@pytest.mark.parametrize("entry", ["spin", "text", "legacy_text"])
def test_board_quantity_handlers_update_concern_without_waiting_for_bom_event(
    workflow: types.SimpleNamespace, entry: str
) -> None:
    """Estimator quantity changes concern immediately, including its hidden panel."""
    # At ten times BOM demand, 40 in stock covers exactly two boards.
    window = workflow.make_window([part("R1"), part("R2")], {"C1": 40})
    window.bom_estimator_board_count = 5
    window.bom_estimator_show = False
    window.populate_footprint_list()
    workflow.drain()
    assert window.partlist_data_model.stock_concern_refs == {"R1", "R2"}
    # Older wx has no SetIncrement. The generic control also keeps its old
    # numeric value while the user edits the text.
    wx = MagicMock()
    parent = MagicMock()
    handlers = {}
    state = types.SimpleNamespace(value=5, text="5")

    def set_value(value: int) -> None:
        state.value = value
        state.text = str(value)

    control = types.SimpleNamespace(
        GetValue=lambda: state.value, SetValue=set_value, Bind=handlers.__setitem__
    )
    if entry != "legacy_text":
        control.GetTextValue = lambda: state.text
    wx.SpinCtrl.return_value = control
    with load_siblings(
        "_stock_estimator",
        ["bom_widget"],
        {
            "wx": wx,
            "_stock_estimator.helpers": module("helpers", HighResWxSize=MagicMock()),
        },
    ) as modules:
        widget = modules["bom_widget"].BomEstimatorWidget(
            parent,
            window=window,
            board_count=5,
            force_standard=False,
            on_board_count=window._set_bom_estimator_board_count,
            on_force_standard_changed=MagicMock(),
            on_details=MagicMock(),
            on_help=MagicMock(),
        )
    timer_handler = parent.Bind.call_args.args[1]
    for entered, expected in ((2, 2), (3, 5), (4, 5), (1, 2), (7, 10), (12, 15)):
        previous = window.bom_estimator_board_count
        state.text = str(entered)
        if entry != "text":
            state.value = entered
        if entry == "spin":
            handlers[wx.EVT_SPINCTRL](None)
        else:
            widget.text_timer.StartOnce.reset_mock()
            handlers[wx.EVT_TEXT](None)
            widget.text_timer.StartOnce.assert_called_once_with(300)
            assert window.bom_estimator_board_count == previous
            assert state.text == str(entered)
            timer_handler(None)
        assert state.value == expected
        assert state.text == str(expected)
        assert window.settings["general"]["bom_estimator_boards"] == expected
        concerns = set() if expected == 2 else {"R1", "R2"}
        assert window.partlist_data_model.stock_concern_refs == concerns
        assert workflow.posted == []

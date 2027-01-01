"""Production windows with real wx controls and isolated board/catalog boundaries."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from functools import partial
import importlib
import json
import logging
import os
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import MagicMock, Mock, patch
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest

from .correction_test_support import make_library
from .native_kicad_support import native_bindings
from .native_wx_support import pump, run_native, wait_until
from .variant_native_support import Board, Footprint, Variant
from .wx_harness import ROOT, module, package_stubs, temporary_modules

__all__ = ["native_bindings", "plugin_action_host", "window_ui"]


class _SelectedItem:
    """Retain selection flags like native board items."""

    def __init__(self) -> None:
        self.selected = False

    def SetSelected(self) -> None:
        self.selected = True

    def ClearSelected(self) -> None:
        self.selected = False

    def IsSelected(self) -> bool:
        return self.selected


class _SelectableFootprint(Footprint, _SelectedItem):
    """Combine native variant state with observable board selection."""

    def __init__(
        self, board: Any, component: str, ref: str = "R1", *, schematic_path: str = ""
    ) -> None:
        Footprint.__init__(self, board, component, ref)
        _SelectedItem.__init__(self)
        self.schematic_path = schematic_path

    def GetPath(self) -> Any:
        """Read the retained schematic link independently of the display reference."""
        return SimpleNamespace(AsString=lambda: self.schematic_path)

    def GetFPID(self) -> Any:
        return SimpleNamespace(
            GetLibItemName=lambda: self.GetFPIDAsString().rsplit(":", 1)[-1]
        )

    def GetOrientation(self) -> Any:
        return SimpleNamespace(AsDegrees=self.GetOrientationDegrees)


class _Pcbnew:
    """Return the live board and its current selection, including other items."""

    def __init__(self, board: Any, pcbnew_module: Any) -> None:
        self.board = board
        self.LoadBoard = lambda filename: pcbnew_module.LoadBoard(filename)
        for name in (
            "PCB_IO_MGR",
            "IO_MGR",
            "FOOTPRINT_VARIANT",
            "GetSettingsManager",
        ):
            if hasattr(pcbnew_module, name):
                setattr(self, name, getattr(pcbnew_module, name))
        self.other_items: list[_SelectedItem] = []
        self.Refresh = MagicMock()
        self.GetBuildVersion = pcbnew_module.GetBuildVersion
        self.GetMajorMinorVersion = pcbnew_module.GetMajorMinorVersion

    def GetBoard(self) -> Any:
        return self.board

    def GetCurrentSelection(self) -> list[Any]:
        return [
            item
            for item in (*self.board.GetFootprints(), *self.other_items)
            if item.IsSelected()
        ]


class _SavedBoards:
    """Separate explicitly saved fixture boards from the mutable editor state."""

    def __init__(self) -> None:
        self.snapshots: dict[Path, tuple[bytes, Any]] = {}
        self.component_ids: dict[str, str] = {}
        self.sequence = 0

    def _serialize_footprint(self, footprint: Any) -> str:
        """Write real PCB grammar while assigning stable UUIDs to fixture labels."""
        component = footprint.m_Uuid.AsString()
        try:
            identity = str(UUID(component))
        except ValueError:
            identity = str(uuid5(NAMESPACE_URL, f"kicad-window-fixture:{component}"))
        self.component_ids[identity] = component

        def quote(text: str) -> str:
            """Preserve Unicode while escaping quoted native field values."""
            return json.dumps(text, ensure_ascii=False)

        fields = "\n".join(
            f"    (property {quote(field.GetName())} {quote(field.GetText())})"
            for field in footprint.GetFields()
        )
        flags = footprint.GetAttributes()
        attributes = " ".join(
            name
            for bit, name in (
                (1, "smd"),
                (4, "exclude_from_pos_files"),
                (8, "exclude_from_bom"),
                (64, "dnp"),
            )
            if flags & bit
        )
        variant_fields = "\n".join(
            f"    (variant (name {quote(name)}) "
            + " ".join(
                f"(field (name {quote(field)}) (value {quote(value)}))"
                for field, value in variant.fields.items()
            )
            + ")"
            for name, variant in footprint.variants.items()
        )
        return (
            f"  (footprint {quote(footprint.GetFPIDAsString())}\n"
            f'    (layer "F.Cu") (uuid "{identity}")\n'
            + fields
            + f"\n    (attr {attributes})\n"
            + variant_fields
            + "\n  )\n"
        )

    def save(self, board: Any, filename: Optional[str] = None) -> None:
        """Model an explicit user save with new bytes and a detached board copy."""
        path = Path(filename or board.GetFileName()).resolve()
        snapshot = deepcopy(board)
        snapshot.GetFileName = lambda: str(path)
        snapshot.modified = False
        self.sequence += 1
        parts = snapshot.GetFootprints()
        version = 20260206 if any(part.variants for part in parts) else 20241229
        contents = (
            f"(kicad_pcb (version {version}) (generator pcbnew)\n"
            f'  (generator_version "fixture-save-{self.sequence}")\n'
            '  (general (thickness 1.6)) (paper "A4")\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
            "  (setup (pad_to_mask_clearance 0))\n"
            + "".join(self._serialize_footprint(part) for part in parts)
            + ")\n"
        ).encode("utf-8")
        path.write_bytes(contents)
        self.snapshots[path] = (contents, snapshot)
        board.modified = False

    def load(self, filename: str) -> Any:
        """Return a fresh read-only-load result, never the current editor object."""
        path = Path(filename).resolve()
        if path not in self.snapshots:
            raise OSError(f"No saved fixture PCB snapshot: {path}")
        contents, snapshot = self.snapshots[path]
        if path.read_bytes() != contents:
            raise OSError(f"Saved fixture PCB changed outside an explicit save: {path}")
        return deepcopy(snapshot)


def button(wx: Any, control: Any) -> None:
    """Dispatch the command through its real control binding."""
    event = wx.CommandEvent(wx.wxEVT_BUTTON, control.GetId())
    event.SetEventObject(control)
    control.GetEventHandler().ProcessEvent(event)


def native_read(ui: Any, board: Any = None) -> Any:
    """Read ``board``, by default the one the window opened, as the matrix interprets it.

    The read passes none of the window's checks, so a test that trips the
    board lock or opens another board can still ask what the board holds.
    """
    editor = _Pcbnew(ui.board if board is None else board, ui.pcbnew)
    snapshot = ui.swig.SwigBackend(editor).snapshot()
    return ui.assembly.assembly_snapshot(snapshot, ui.cache.board_id)


def choose_output(ui: Any, variant: str) -> None:
    """Change the real choice and dispatch its native command handler."""
    choice = ui.controller.output_choice
    index = [item.name for item in ui.controller.session.snapshot.variants].index(
        variant
    )
    choice.SetSelection(index)
    event = ui.wx.CommandEvent(ui.wx.wxEVT_CHOICE, choice.GetId())
    event.SetInt(index)
    event.SetEventObject(choice)
    choice.GetEventHandler().ProcessEvent(event)


def select_result(ui: Any, selector: Any, lcsc: Optional[str] = None) -> None:
    """Deliver the actual DataView selection event and check button availability.

    The first result is selected, or the one with the given LCSC number.
    """
    model = selector.part_list_model
    (row,) = (
        [model.data[0]]
        if lcsc is None
        else [row for row in model.data if row[model.columns["lcsc"]] == lcsc]
    )
    item = model.ObjectToItem(row)
    selector.part_list.Select(item)
    event = ui.wx.dataview.DataViewEvent(
        ui.wx.dataview.wxEVT_DATAVIEW_SELECTION_CHANGED, selector.part_list, item
    )
    selector.part_list.GetEventHandler().ProcessEvent(event)
    assert selector.select_part_button.IsEnabled()


def focus(
    ui: Any, variant: Optional[str] = "A", field: str = "lcsc", row: int = 0
) -> Any:
    """Select one component block and focus its requested field in the real grid."""
    view = ui.controller.view
    view.select_components((view.model.rows[row].component_id,), variant, field)
    pump(ui.wx)
    return view.selected_target


def activate_popup(ui: Any, variant: str, field: str, label: str) -> None:
    """Select a real popup item with native keys, without injecting menu commands."""
    from .variant_matrix_native_test_support import click_native_cell

    view, wx = ui.controller.view, ui.wx
    ui.dialog.Raise()
    view.SetFocus()
    wait_until(wx, ui.dialog.IsActive, reason="Plugin frame did not become active")
    # Build the simulator once: on X11 its constructor yields to pending events,
    # so a key timer that is already due would send its key during the yield,
    # ahead of the key whose press is constructing it.
    simulator = wx.UIActionSimulator()
    delivered: list[bool] = []
    timers: list[Any] = []

    def press(*keys: int) -> None:
        for key in keys:
            delivered.append(simulator.KeyDown(key) and simulator.KeyUp(key))

    def opened(event: Any) -> None:
        labels = [item.GetItemLabelText() for item in event.GetMenu().GetMenuItems()]
        if label in labels:
            # One callback sends the whole sequence, so a late event loop
            # cannot deliver Return before the Down presses that select.
            keys = [wx.WXK_DOWN] * (labels.index(label) + 1) + [wx.WXK_RETURN]
            timers.append(wx.CallLater(100, press, *keys))
        event.Skip()

    view.Bind(wx.EVT_MENU_OPEN, opened)
    escape = wx.CallLater(1500, press, wx.WXK_ESCAPE)
    try:
        click_native_cell(
            view, wx, 0, view.model.column_for(variant, field), right=True
        )
    finally:
        view.Unbind(wx.EVT_MENU_OPEN, handler=opened)
        for timer in [escape, *timers]:
            timer.Stop()
    assert len(delivered) >= 2 and all(delivered), "Native menu input was not delivered"


@contextmanager
def modal_handler(
    ui: Any, dialog_type: type, interact: Callable[[Any], None]
) -> Iterator[list[Any]]:
    """Interact inside a real modal loop, surfacing errors after safe unwinding."""
    visited: list[Any] = []
    failures: list[BaseException] = []
    original = dialog_type.ShowModal

    def show(dialog: Any) -> int:
        visited.append(dialog)

        def inspect() -> None:
            try:
                interact(dialog)
            except BaseException as error:
                failures.append(error)
            finally:
                if dialog and dialog.IsModal():
                    dialog.EndModal(ui.wx.ID_CANCEL)

        timer = ui.wx.CallLater(1, inspect)
        try:
            result = original(dialog)
        finally:
            timer.Stop()
        if failures:
            raise failures[0]
        return result

    with patch.object(dialog_type, "ShowModal", show):
        yield visited
    if failures:
        raise failures[0]


@contextmanager
def plugin_action_host(ui: Any, host: Any) -> Iterator[Callable[[], None]]:
    """Route production actions through real wx menus with a simulated KiCad host.

    This fixture exercises native wx event routing, not KiCad's C++ undo stack.
    The separate plugin action tests model that source-inspected transaction.
    """
    wx = ui.wx
    plugin = ui.plugin.JLCPCBPlugin()
    menu = wx.Menu()
    command = menu.Append(wx.ID_ANY, plugin.name)
    menubar = wx.MenuBar()
    menubar.Append(menu, "Tools")
    previous = host.GetMenuBar()
    host.SetMenuBar(menubar)
    running = False

    def invoke() -> None:
        nonlocal running
        running = True
        try:
            plugin.Run()
        finally:
            running = False

    def on_menu(event: Any) -> None:
        invoke()

    host.Bind(wx.EVT_MENU, on_menu, id=command.GetId())
    try:
        with (
            patch.object(ui.plugin.pcbnew, "GetBoard", lambda: ui.board, create=True),
            patch.object(
                ui.plugin.pcbnew, "IsActionRunning", lambda: running, create=True
            ),
        ):
            yield invoke
    finally:
        host.Unbind(wx.EVT_MENU, handler=on_menu, id=command.GetId())
        host.SetMenuBar(previous)
        menubar.Destroy()


def begin_generation(ui: Any) -> Any:
    """Start a run of Generate as the window does; ``end_generation`` ends it."""
    run = ui.dialog.session.open_generation(
        ui.dialog.fabrication,
        ui.controller.session,
        run_drc=list,
    )
    try:
        run.begin(())
    except BaseException:
        run.end()
        raise
    ui.controller.generation_started()
    return run


def end_generation(ui: Any, run: Any) -> None:
    """End a run however it went, and show the matrix again."""
    try:
        run.end()
    finally:
        ui.controller.refresh()


def run_frames(ui: Any, *checks: Callable[[Any], None]) -> None:
    """Exercise actual modeless plugin windows after their action has returned."""

    def run_one(
        host: Any, wx: Any, invoke: Callable[[], None], check: Callable[[Any], None]
    ) -> None:
        errors: list[BaseException] = []
        frames: list[Any] = []
        completed = False

        def inspect(frame: Any, check: Callable[[Any], None] = check) -> None:
            nonlocal completed
            try:
                assert frame.IsShown() and frame.IsEnabled()
                assert host.IsEnabled()
                pump(wx)
                ui.dialog = frame
                ui.invoke_plugin = invoke
                ui.controller = frame._variant_controller
                ui.cache = (
                    ui.controller.cache if ui.controller is not None else frame.store
                )
                check(ui)
            except BaseException as error:
                errors.append(error)
            finally:
                try:
                    controller = frame._variant_controller
                    if controller is not None and controller.session.generating:
                        frame.fabrication.abort_generation()
                        controller.session.end_generation()
                        controller.refresh()
                    if frame and not frame.IsBeingDeleted():
                        frame.Close(force=bool(errors))
                    assert frame._part_selector is None
                except BaseException as error:
                    errors.append(error)
                completed = True

        factory = ui.mainwindow.JLCPCBTools

        def constructor(parent: Any, backend: Any) -> Any:
            """Open the window on the fixture's editor, with the plugin's commit."""
            ui.defaults_path.write_text(json.dumps(ui.settings))
            frame = factory(parent, ui.open_backend(backend._commit))
            frames.append(frame)
            return frame

        previous_loop = wx.EventLoopBase.GetActive()
        ui.mainwindow.JLCPCBTools = constructor
        try:
            invoke()
        finally:
            ui.mainwindow.JLCPCBTools = factory
        assert len(frames) == 1, ui.messages
        frame = frames[0]
        assert frame.IsShown() and host.IsEnabled()
        assert wx.EventLoopBase.GetActive() is previous_loop
        wx.CallAfter(inspect, frame)
        wait_until(wx, lambda: completed)
        assert completed
        assert host.IsEnabled()
        assert wx.EventLoopBase.GetActive() is previous_loop
        wait_until(wx, lambda: not frame)
        if errors:
            raise errors[0]

    def exercise(host: Any, wx: Any) -> None:
        with plugin_action_host(ui, host) as invoke:
            for check in checks:
                run_one(host, wx, invoke, check)

    run_native(exercise)


@pytest.fixture
def window_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[Any]:
    """Load actual windows once; replace native PCB and supplier data only."""
    if os.environ.get("KICAD_JLCPCB_NATIVE_TESTS") != "1":
        pytest.skip("native wx checks require an enabled desktop session")
    wx = pytest.importorskip("wx")
    package = "_variant_windows"
    if request.node.get_closest_marker("native_kicad"):
        pcbnew = request.getfixturevalue("native_bindings").pcbnew
        if "native_window_board" in request.fixturenames:
            # The test supplies its own saved board instead of the variant one.
            board = request.getfixturevalue("native_window_board")
        else:
            board = pcbnew.BOARD()
            for name in ("A", "B", "Default"):
                board.AddVariant(name)
            for index in range(3):
                fp = pcbnew.FOOTPRINT(board)
                fp.SetReference(f"R{index + 1}")
                fp.SetValue("10k")
                fp.SetFPID(pcbnew.LIB_ID("Resistor_SMD", "R_0603_1608Metric"))
                fp.SetField("LCSC", "C1")
                board.Add(fp)
            board.SetFileName(str(tmp_path / "native-dialog.kicad_pcb"))
            assert pcbnew.SaveBoard(board.GetFileName(), board, True)
    else:

        class ActionPlugin:
            """Initialize defaults as KiCad's real Python base does."""

            def __init__(self) -> None:
                self.defaults()

            def defaults(self) -> None:
                """Permit the production action class to provide its defaults."""

        board = Board()
        board.parts = [_SelectableFootprint(board, "component-1")]
        path = tmp_path / "board.kicad_pcb"
        path.write_text("(kicad_pcb)\n")
        board.GetFileName = lambda: str(path)
        board.GetDesignSettings = lambda: SimpleNamespace(
            GetAuxOrigin=lambda: SimpleNamespace(x=0, y=0)
        )
        pcbnew = module(
            "pcbnew",
            Refresh=lambda: None,
            GetBuildVersion=lambda: "10.0-test",
            GetMajorMinorVersion=lambda: "10.0",
            FOOTPRINT_VARIANT=lambda name: Variant(name=name),
            ActionPlugin=ActionPlugin,
        )
    pending_threads: list[Callable[[], None]] = []
    ui = SimpleNamespace(
        wx=wx,
        board=board,
        path=tmp_path,
        messages=[],
        created_libraries=[],
        failure="healthy",
        pcbnew=pcbnew,
        supplier=SimpleNamespace(fetch_iter=Mock(return_value=iter(()))),
        pending_threads=pending_threads,
        acknowledge_legacy_audits=True,
        legacy_audit_notifications=[],
    )
    if request.node.get_closest_marker("native_kicad"):

        def save_board(source: Any = None, filename: Optional[str] = None) -> None:
            """Use the actual native serialization only when explicitly requested."""
            current = ui.board if source is None else source
            assert pcbnew.SaveBoard(filename or current.GetFileName(), current, True)

    else:
        saved_boards = _SavedBoards()
        saved_boards.save(board)
        pcbnew.LoadBoard = saved_boards.load

        def load_saved_board(file_type: Any, filename: str) -> Any:
            """Model the uncached native file reader independently of LoadBoard."""
            assert file_type == "fixture-kicad-sexp"
            return saved_boards.load(filename)

        pcbnew.PCB_IO_MGR = SimpleNamespace(
            KICAD_SEXP="fixture-kicad-sexp", Load=load_saved_board
        )

        def save_board(source: Any = None, filename: Optional[str] = None) -> None:
            """Persist only an explicit fixture user-save step."""
            saved_boards.save(ui.board if source is None else source, filename)

    def reload_board(filename: Optional[str] = None) -> None:
        """Discard unsaved editor changes by loading a detached saved board."""
        path = filename or ui.board.GetFileName()
        if request.node.get_closest_marker("native_kicad"):
            manager = getattr(pcbnew, "PCB_IO_MGR", None) or pcbnew.IO_MGR
            ui.board = manager.Load(manager.KICAD_SEXP, path)
        else:
            ui.board = pcbnew.LoadBoard(path)

    ui.save_board = save_board
    ui.reload_board = reload_board

    def defer_thread(
        *, target: Callable[..., None], daemon: bool, args: tuple[Any, ...] = ()
    ) -> Any:
        return SimpleNamespace(
            start=lambda: pending_threads.append(partial(target, *args))
        )

    def run_worker() -> None:
        """Run the next production worker off-thread; leave wx delivery queued."""
        target = pending_threads.pop(0)
        failures: list[BaseException] = []

        def run() -> None:
            try:
                target()
            except BaseException as error:
                failures.append(error)

        worker = Thread(target=run, daemon=True)
        worker.start()
        worker.join(timeout=1)
        assert not worker.is_alive(), "Deterministic supplier worker did not finish"
        if failures:
            raise failures[0]

    ui.run_worker = run_worker

    def open_backend(commit: Any = None) -> Any:
        """Return a backend for a window on an editor of its own, ``ui.editor``."""
        ui.editor = _Pcbnew(ui.board, ui.pcbnew)
        return ui.swig.SwigBackend(ui.editor, commit=commit)

    ui.open_backend = open_backend
    monkeypatch.syspath_prepend(str(ROOT / "lib"))
    levels = {name: logging.getLogger(name).level for name in ("requests", "urllib3")}
    with temporary_modules(
        {**package_stubs(package), "pcbnew": pcbnew}, namespaces=(package,)
    ):
        main = importlib.import_module(package + ".mainwindow")
        if not request.node.get_closest_marker("native_kicad"):
            read_saved_pcb = main.read_saved_pcb_assignments

            def read_saved_fixture_pcb(filename: str) -> tuple[Any, ...]:
                """Parse actual PCB bytes, translating only known fixture UUID labels."""
                # The parser validates every field and UUID from disk unchanged.
                # Existing window tests use selection labels such as component-1;
                # unknown UUIDs remain untouched so identity mismatches still fail.
                return tuple(
                    replace(
                        part,
                        component_id=saved_boards.component_ids.get(
                            part.component_id, part.component_id
                        ),
                    )
                    for part in read_saved_pcb(filename)
                )

            monkeypatch.setattr(
                main, "read_saved_pcb_assignments", read_saved_fixture_pcb
            )
        controller = importlib.import_module(package + ".variant.controller")
        library = importlib.import_module(package + ".library")
        ui.assembly = importlib.import_module(package + ".variant.assembly")
        ui.swig = importlib.import_module(package + ".kicad_backend.swig")
        ui.mainwindow = ui.main = main
        ui.module = controller
        ui.view = importlib.import_module(package + ".variant.matrix_view")
        ui.plugin = importlib.import_module(package + ".plugin")
        ui.standalone = importlib.import_module(package + ".__main__")
        ui.selector_module = importlib.import_module(package + ".partselector")
        columns = importlib.import_module(package + ".partselector_columns")

        class Catalog(library.Library):
            """Deterministic supplier state with real temporary correction storage."""

            def __init__(self, parent: Any) -> None:
                self.__dict__.update(vars(make_library(library, tmp_path)))
                self.dialog = self.parent = parent
                self.localcorrectionsdb_file = str(
                    Path(parent.project_path) / "jlcpcb" / "project.db"
                )
                self.stock = 10
                self.config_refreshes = 0
                self.selected_library = "old"
                self.partsdb_file = "old/parts.db"
                self.state = (
                    main.LibraryState.UPDATE_NEEDED
                    if ui.failure == "missing"
                    else main.LibraryState.INITIALIZED
                )
                self.download_attempt = 1
                self.download_running = False
                self.usable = ui.failure != "unreadable"
                self.category_map = {}
                self.reads: list[str] = []
                self.parts: dict[str, dict[str, Any]] = {}
                self.update = MagicMock()
                self.search = MagicMock(side_effect=self._search)
                ui.catalog = self
                ui.created_libraries.append(self)

            download_attempt = 1

            def get_parts_db_info(self) -> Any:
                if ui.failure == "metadata_io_error":
                    raise OSError("Catalog metadata is unavailable")
                return (
                    SimpleNamespace(last_update=42)
                    if ui.failure == "invalid_metadata"
                    else None
                )

            def get_part_details(self, lcsc: str) -> dict[str, Any]:
                self.reads.append(lcsc)
                return dict(
                    self.parts.get(
                        lcsc,
                        {"stock": self.stock, "type": "Basic", "price": "1-:0.10"},
                    )
                )

            def is_download_running(self) -> bool:
                return self.download_running

            def has_usable_parts_catalog(self, *, check_integrity: bool = True) -> bool:
                return self.usable

            def refresh_library_config(self) -> bool:
                if self.download_running:
                    return False
                self.config_refreshes += 1
                settings = self.dialog.settings["library"]
                self.selected_library = settings["selected_library"]
                self.partsdb_file = settings["data_path"] + "/parts.db"
                self.usable = "missing" not in settings.values()
                self.state = (
                    main.LibraryState.INITIALIZED
                    if self.usable
                    else main.LibraryState.UPDATE_NEEDED
                )
                self.stock = 90
                return True

            @property
            def categories(self) -> list[str]:
                return []

            def get_subcategories(self, category: str) -> list[str]:
                return []

            def _search(self, parameters: Any) -> list[tuple[str, ...]]:
                row = {"LCSC Part": "C321", "Library Type": "Basic", "Stock": "10000"}
                return [tuple(row.get(field, "") for field in columns.DB_FIELDS)]

        settings = json.loads((ROOT / "default_settings.json").read_text())
        settings["library"].update(
            selected_library="old", data_path=str(tmp_path / "catalog")
        )
        settings["part_preferences"]["remember_lcsc_assignments"] = False
        ui.settings = settings
        ui.defaults_path = tmp_path / "default_settings.json"
        ui.settings_path = tmp_path / "settings.json"
        ui.defaults_path.write_text(json.dumps(settings))
        monkeypatch.setattr(main, "PLUGIN_PATH", tmp_path)
        monkeypatch.setattr(main, "Library", Catalog)
        monkeypatch.setattr(
            main.JLCPCBTools,
            "init_logger",
            lambda frame: setattr(frame, "logger", logging.getLogger(__name__)),
        )
        worker = importlib.import_module(package + ".enrichment.worker")
        monkeypatch.setattr(worker, "Thread", defer_thread)
        monkeypatch.setattr(
            worker, "LCSCAssemblyMetadataProvider", lambda **_kwargs: ui.supplier
        )
        requests = importlib.import_module("requests")
        monkeypatch.setattr(
            requests.sessions.Session,
            "request",
            MagicMock(
                side_effect=AssertionError("Window fixtures must not contact suppliers")
            ),
        )
        monkeypatch.setattr(
            wx, "MessageBox", lambda text, *args, **kwargs: ui.messages.append(text)
        )
        # Native suites are not about the one-time migration notice; skip it so
        # re-init_store cannot hang on GTK MessageDialog, ack-write project.db, or
        # shadow GenericMessageDialog.ShowModal (which inherits from MessageDialog).
        monkeypatch.setattr(
            main.JLCPCBTools,
            "_maybe_show_schematic_storage_notice",
            lambda _self, _preexisted: None,
        )
        show_legacy_audit = main.JLCPCBTools._show_pending_legacy_migration_audit

        def acknowledge_legacy_audit(frame: Any, *, interactive: bool) -> None:
            """Acknowledge only unrelated migration-audit notices, never save prompts."""
            if not ui.acknowledge_legacy_audits or not interactive:
                show_legacy_audit(frame, interactive=interactive)
                return

            def acknowledge(dialog: Any) -> int:
                assert dialog.GetCaption() == "Legacy assignment migration"
                ui.legacy_audit_notifications.append(dialog.GetMessage())
                return wx.ID_OK

            # Scoped to the audit method so outer close/lock modal handlers do
            # not schedule two interactions for this separate notification.
            # Audit-specific tests disable this shim and exercise the real modal.
            with patch.object(wx.GenericMessageDialog, "ShowModal", acknowledge):
                show_legacy_audit(frame, interactive=interactive)

        monkeypatch.setattr(
            main.JLCPCBTools,
            "_show_pending_legacy_migration_audit",
            acknowledge_legacy_audit,
        )

        ui.run = partial(run_frames, ui)
        try:
            yield ui
        finally:
            for name, level in levels.items():
                logging.getLogger(name).setLevel(level)

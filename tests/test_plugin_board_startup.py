"""Saved-board and catalog recovery contracts through actual plugin constructors."""

from dataclasses import replace
from pathlib import Path
import sqlite3
from typing import Any
from unittest.mock import Mock, patch

import pytest

from .native_window_support import focus, modal_handler, plugin_action_host, window_ui
from .native_wx_support import run_native, wait_until

__all__ = ["window_ui"]
pytestmark = pytest.mark.native_wx


@pytest.mark.parametrize("filename", ["", "missing.kicad_pcb", "notes.txt"])
def test_unsaved_board_rejected_before_wx_or_database_initialization(
    window_ui: Any, monkeypatch: pytest.MonkeyPatch, filename: str
) -> None:
    ui = window_ui
    board_filename = str(ui.path / filename) if filename else ""
    if filename == "notes.txt":
        Path(board_filename).write_text("not a PCB")
    monkeypatch.setattr(ui.board, "GetFileName", lambda: board_filename)

    def check(host: Any, wx: Any) -> None:
        with (
            patch.object(
                wx, "GetApp", side_effect=AssertionError("Window creation began")
            ),
            pytest.raises(ValueError, match="[Ss]ave|existing"),
        ):
            ui.mainwindow.JLCPCBTools(host, ui.open_backend())
        assert not (ui.path / "jlcpcb").exists()

    run_native(check)


@pytest.mark.parametrize(
    "error", [ValueError("Save the PCB first"), RuntimeError("Database is unavailable")]
)
def test_plugin_reports_startup_error_without_showing_partial_window(
    window_ui: Any, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    constructor = Mock(side_effect=error)
    monkeypatch.setattr(window_ui.mainwindow, "JLCPCBTools", constructor)

    def check(host: Any, wx: Any) -> None:
        with plugin_action_host(window_ui, host) as invoke:
            invoke()

    run_native(check)
    assert constructor.call_count == 1
    parent, backend = constructor.call_args.args
    assert parent is None and callable(backend._commit)
    assert window_ui.messages == [str(error)]


@pytest.mark.parametrize(
    "step", ["load_settings", "load_settings_document", "init_data"]
)
def test_failed_start_leaves_no_hidden_frame(
    window_ui: Any, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """A frame nobody sees would keep KiCad running after its last window closes.

    It must not keep the next window from moving the databases either.
    """
    ui = window_ui
    error = TimeoutError("Another KiCad window is moving the files")
    held = Mock()
    monkeypatch.setattr(ui.mainwindow.UserData, "move", lambda _data: held)
    fails = ui.mainwindow.JLCPCBTools
    if step == "load_settings_document":
        fails = ui.mainwindow
    monkeypatch.setattr(fails, step, Mock(side_effect=error))

    def check(host: Any, wx: Any) -> None:
        before = set(wx.GetTopLevelWindows())
        with pytest.raises(TimeoutError):
            ui.mainwindow.JLCPCBTools(host, ui.open_backend())
        wait_until(wx, lambda: set(wx.GetTopLevelWindows()) == before)
        assert held.close.called == (step != "load_settings")

    run_native(check)


def _assert_only_plugin_frame(ui: Any) -> None:
    frames = ui.wx.GetTopLevelWindows()
    assert [w for w in frames if isinstance(w, type(ui.dialog))] == [ui.dialog]
    assert not ui.messages


def test_repeat_launch_brings_back_the_same_native_frame(window_ui: Any) -> None:
    """Exercise repeat launches and a close/reopen through the real action."""

    def check(ui: Any) -> None:
        frame = ui.dialog
        frame.Hide()
        with (
            patch.object(frame, "Raise", wraps=frame.Raise) as raised,
            patch.object(frame, "SetFocus", wraps=frame.SetFocus) as focused,
        ):
            ui.invoke_plugin()
        assert frame.IsShown()
        raised.assert_called_once_with()
        focused.assert_called_once_with()
        _assert_only_plugin_frame(ui)

    window_ui.run(check, check)


@pytest.mark.os_input
@pytest.mark.parametrize("state", ["covered", "minimized", "hidden"])
def test_repeat_launch_activates_existing_frame(window_ui: Any, state: str) -> None:
    """A second launch restores the original window and takes focus from the editor."""

    def check(ui: Any) -> None:
        wx = ui.wx
        frame = ui.dialog
        editor = wx.GetApp().GetTopWindow()
        wait_until(wx, frame.IsActive)
        editor.Raise()
        editor.SetFocus()
        wait_until(wx, lambda: editor.IsActive() and not frame.IsActive())

        if state == "minimized":
            frame.Iconize()
            wait_until(wx, frame.IsIconized)
        elif state == "hidden":
            frame.Hide()
            assert not frame.IsShown()
        else:
            assert frame.IsShown() and not frame.IsIconized()

        ui.invoke_plugin()

        wait_until(
            wx,
            lambda: frame.IsShown() and not frame.IsIconized() and frame.IsActive(),
            reason=f"Repeat launch did not restore and activate the {state} frame",
        )
        _assert_only_plugin_frame(ui)

    window_ui.run(check)


@pytest.mark.parametrize("variants", [False, True])
@pytest.mark.parametrize("database_state", ["missing", "read_only", "invalid"])
def test_existing_project_database_cannot_abort_plugin_action(
    window_ui: Any, variants: bool, database_state: str
) -> None:
    """Both modes derive mappings from the board despite unusable legacy storage."""
    ui = window_ui
    if not variants:
        ui.board.names.clear()
        ui.board.current = ""
    database = ui.path / "jlcpcb" / "project.db"
    before = None
    if database_state != "missing":
        database.parent.mkdir()
        if database_state == "read_only":
            with sqlite3.connect(database) as connection:
                connection.execute(
                    "CREATE TABLE part_info (reference TEXT PRIMARY KEY)"
                )
            database.chmod(0o444)
        else:
            database.write_bytes(b"historical optional data unavailable")
        before = database.read_bytes()

    def check(ui: Any) -> None:
        assert ui.dialog.settings_button.IsEnabled()
        assert ui.dialog._variant_mode is variants
        if variants:
            assert ui.controller.session.reliable
            assert ui.dialog.generate_button.IsEnabled()
        else:
            assert ui.dialog._variant_controller is None
            assert not ui.dialog._project_storage_unavailable
            assert ui.dialog.store.get_part("R1")["lcsc"] == "C1"
        if before is None:
            assert not database.exists()
        elif before is not None:
            assert database.read_bytes() == before
        report = ui.path / "jlcpcb" / "schematic-save-report.txt"
        if database_state == "missing":
            with patch.object(ui.wx.GenericMessageDialog, "ShowModal") as show:
                assert ui.dialog.Close() is True
                show.assert_not_called()
            assert not database.exists() and not report.exists()
        else:

            def acknowledge(dialog: Any) -> None:
                assert dialog.GetCaption() == "Schematic assignments preserved"
                assert str(report) in dialog.GetMessage()
                assert "Legacy recovery remains incomplete" in report.read_text(
                    encoding="utf-8"
                )
                assert database.read_bytes() == before
                dialog.EndModal(ui.wx.ID_OK)

            with modal_handler(ui, ui.wx.GenericMessageDialog, acknowledge) as dialogs:
                assert ui.dialog.Close() is True
            assert len(dialogs) == 1
            assert database.read_bytes() == before

    try:
        ui.run(check)
    finally:
        if database_state == "read_only":
            database.chmod(0o644)


def test_native_variant_reopening_restores_saved_impedance_without_writes(
    window_ui: Any,
) -> None:
    """Real toolbar controls restore an enabled draft without modifying storage."""
    saved: dict[str, Any] = {}

    def configure(ui: Any) -> None:
        controls = ui.dialog._impedance
        assert not Path(ui.cache.dbfile).exists()
        config = replace(controls.config, enabled=True)
        controls._save(config)
        controls._update_saved_status()
        assert controls.checkbox.GetValue()
        saved.update(
            config=config,
            revision=controls.revision,
            contents=Path(ui.cache.dbfile).read_bytes(),
        )

    def reopened(ui: Any) -> None:
        controls = ui.dialog._impedance
        assert controls.checkbox.IsEnabled() and controls.checkbox.GetValue()
        assert controls.config == saved["config"]
        assert controls.revision == saved["revision"]
        assert Path(ui.cache.dbfile).read_bytes() == saved["contents"]
        assert ui.controller.session.reliable and not ui.messages

    window_ui.run(configure, reopened)


def test_startup_failure_stops_library_download(
    window_ui: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ui = window_ui
    ui.failure = "missing"
    monkeypatch.setattr(
        ui.mainwindow.JLCPCBTools,
        "init_store",
        Mock(side_effect=ValueError("The native board is unavailable")),
    )

    def check(ui: Any) -> None:
        assert ui.controller is None and ui.dialog._project_storage_unavailable
        ui.catalog.update.assert_not_called()
        assert ui.dialog.settings_button.IsEnabled()

    ui.run(check)


@pytest.mark.parametrize(
    "failure",
    ["healthy", "missing", "unreadable", "invalid_metadata", "metadata_io_error"],
)
def test_catalog_recovery_and_edit_work_after_plugin_action_returns(
    window_ui: Any, failure: str
) -> None:
    """Failed startup recovers and edits through the actual modeless window."""
    window_ui.failure = failure

    def check(ui: Any) -> None:
        frame = ui.dialog
        failed = failure not in {"healthy", "missing"}
        assert frame.IsShown() and frame.IsEnabled()
        assert frame._project_storage_unavailable == failed
        assert (frame._variant_controller is None) == failed
        assert ui.catalog.update.call_count == int(failure == "missing")
        if failed:
            frame._publish_catalog()
            assert frame._project_storage_unavailable
            assert frame._variant_controller is None
        ui.failure = "healthy"
        ui.catalog.usable = True
        ui.catalog.state = ui.mainwindow.LibraryState.INITIALIZED
        frame._publish_catalog()
        controller = ui.controller = frame._variant_controller
        assert controller is not None and controller.view._mutations_enabled
        assert frame.content_panel.GetParent() is frame
        assert controller.panel.GetParent() is frame.content_panel
        assert controller.view.GetParent() is controller.panel
        assert controller.panel.GetContainingSizer() is not None
        assert not frame.footprint_list.IsShown()
        assert frame.is_catalog_available() and not frame._project_storage_unavailable
        controller._on_edit(focus(ui, "A"), "C999")
        assert ui.board.parts[0].GetFieldValueForVariant("A", "LCSC") == "C999"
        assert ui.board.parts[0].GetFieldValueForVariant("B", "LCSC") == "C1"
        assert ui.board.modified
        frame.Close()
        assert controller.closed and not controller.timer.IsRunning()
        assert not ui.messages

    window_ui.run(check)


@pytest.mark.parametrize("started_with_variants", [False, True])
def test_catalog_recovery_keeps_mode_chosen_when_action_started(
    window_ui: Any, started_with_variants: bool
) -> None:
    """Catalog recovery preserves the mode chosen when the window was opened."""
    ui = window_ui
    if not started_with_variants:
        ui.board.names.clear()
    ui.failure = "unreadable"

    def check(ui: Any) -> None:
        frame = ui.dialog
        assert frame._variant_controller is None
        ui.board.names = [] if started_with_variants else ["A"]
        ui.board.current = ""
        ui.failure = "healthy"
        ui.catalog.usable = True
        ui.catalog.state = ui.mainwindow.LibraryState.INITIALIZED
        frame._publish_catalog()
        assert frame._variant_mode == started_with_variants
        if started_with_variants:
            controller = ui.controller = frame._variant_controller
            assert [
                variant.name for variant in controller.session.snapshot.variants
            ] == [""]
            assert controller.view._mutations_enabled
            controller._on_edit(focus(ui, ""), "C999")
            assert ui.board.parts[0].GetFieldValueForVariant("", "LCSC") == "C999"
        else:
            assert frame._variant_controller is None and frame.store is None
            assert frame._project_storage_unavailable
            assert "reopen" in frame.project_storage_status.GetToolTipText().lower()
            frame.init_store()
            assert (
                frame._variant_controller is None and frame._project_storage_unavailable
            )
            assert not ui.board.modified

    ui.run(check)

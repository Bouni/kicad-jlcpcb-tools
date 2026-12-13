"""Open real impedance controls on native boards containing tuning generators."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
import importlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from impedance.board_copy import NativeBoardOwner
from tests.native_kicad_support import native_bindings, requires_native_plotting
from tests.native_wx_support import isolated_native, pump, run_native

pytestmark = [
    pytest.mark.native_kicad,
    pytest.mark.kicad10_impedance,
    requires_native_plotting,
]
__all__ = ["native_bindings"]

_FIXTURE = Path(__file__).parent / "fixtures/impedance/tuning-generator.kicad_pcb"
_GENERATOR_UUID = "4f22a815-3048-42b3-86fa-eb71720d35ae"


class _BoardProvider:
    """Scope editor lookup to the fixture while retaining actual native APIs."""

    def __init__(self, pcbnew: Any, board: Any) -> None:
        self.pcbnew, self.board = pcbnew, board

    def GetBoard(self) -> Any:
        """Return the board owned by this test."""
        return self.board

    def __getattr__(self, name: str) -> Any:
        """Delegate serialization, geometry and settings to KiCad."""
        return getattr(self.pcbnew, name)


def _api(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Load native feature classes independently of ordinary-test wx doubles."""
    package_name = "_impedance_generator_controls_native"
    package = ModuleType(package_name)
    package.__path__ = [str(Path(__file__).resolve().parents[1] / "impedance")]
    monkeypatch.setitem(sys.modules, package_name, package)
    return SimpleNamespace(
        **{
            name: importlib.import_module(f"{package_name}.{name}")
            for name in ("integration", "dialog", "model", "database", "repository")
        }
    )


def _load(pcbnew: Any, path: Path) -> NativeBoardOwner:
    """Keep loaded board ownership independent of pcbnew's global editor."""
    board = pcbnew.PCB_IO_KICAD_SEXPR().LoadBoard(str(path), None)
    assert board is not None
    board.SetFileName(str(path))
    return NativeBoardOwner(board, pcbnew.BOARD.__swig_destroy__)


@contextmanager
def _fixture_board(pcbnew: Any, path: Path, board_format: str) -> Iterator[Any]:
    """Exercise both the supplied older board format and a native saved revision."""
    path.write_bytes(_FIXTURE.read_bytes())
    if board_format == "current":
        with _load(pcbnew, path) as board:
            pcbnew.PCB_IO_MGR.Save(pcbnew.PCB_IO_MGR.KICAD_SEXP, str(path), board)
        assert path.read_bytes() != _FIXTURE.read_bytes()
    with _load(pcbnew, path) as board:
        assert len(board.Generators()) == 1
        assert len(board.GetTracks()) == 49
        yield board


def _saved_draft(api: SimpleNamespace, path: Path) -> tuple[Any, Any, int]:
    """Persist a recognizable unfinished configuration before opening controls."""
    database = api.database.ImpedanceDatabase(path.parent / "project.db")
    repository = api.repository.ImpedanceRepository(
        database, database.resolve_board(path)
    )
    config = api.model.Config(
        specifications=(
            api.model.Specification(
                "tuned-clock",
                "Existing tuned clock",
                "50",
                "single_ended",
                "Default",
                layer_settings=(api.model.LayerSettings("F.Cu", ()),),
            ),
        )
    )
    return repository, config, repository.save(config, 0)


def _board_state(pcbnew: Any, board: Any) -> tuple[Any, ...]:
    """Observe source geometry, generator data, flags and ownership independently."""
    generator = board.ResolveItem(pcbnew.KIID(_GENERATOR_UUID))
    assert isinstance(generator, pcbnew.BOARD_ITEM)
    formatter = pcbnew.PCB_IO_KICAD_SEXPR()
    records = []
    for item in (*board.GetTracks(), generator):
        formatter.Format(item)
        records.append(
            (
                str(item.m_Uuid.AsString()),
                str(formatter.GetStringOutput(True)),
                item.GetFlags(),
                bool(item.thisown),
                int(item.GetBoard().this),
            )
        )
    return (
        tuple(sorted(records)),
        board.GetFlags(),
        board.GetTimeStamp(),
        bool(board.thisown),
        str(board.GetFileName()),
        str(board.GetProject()),
        board.GetDesignSettings().GetBoardThickness(),
        tuple(sorted(board.GetProperties().items())),
        tuple(
            (layer, board.GetLayerName(layer), board.GetLayerType(layer))
            for layer in board.GetEnabledLayers().Seq()
        ),
    )


def _controls(api: SimpleNamespace, frame: Any, provider: Any, dbfile: Path) -> Any:
    """Construct the production toolbar owner and attach real persisted storage."""
    frame.pcbnew = provider
    frame.settings = {}

    def prepare_copper_zones() -> bool:
        """Confirm the fixture has no zones requiring preparation."""
        assert len(provider.GetBoard().Zones()) == 0
        return True

    frame.prepare_copper_zones = prepare_copper_zones
    toolbar = frame.CreateToolBar()
    controls = api.integration.ImpedanceControls(frame, toolbar)
    controls.attach_store(SimpleNamespace(dbfile=dbfile))
    toolbar.Realize()
    assert controls.checkbox.IsEnabled()
    assert controls.configure_button.IsEnabled()
    return controls


def _dispatch(controls: Any, wx: Any, entry: str) -> None:
    """Deliver the same native command event as the product toolbar control."""
    if entry == "checkbox":
        control = controls.checkbox
        control.SetValue(True)
        event = wx.CommandEvent(wx.EVT_CHECKBOX.typeId, control.GetId())
        event.SetInt(1)
    else:
        control = controls.configure_button
        event = wx.CommandEvent(wx.EVT_BUTTON.typeId, control.GetId())
    event.SetEventObject(control)
    assert control.GetEventHandler().ProcessEvent(event)


def _native_dialogs(
    api: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, wx: Any
) -> tuple[list[Any], list[Any], list[str], list[BaseException]]:
    """Cancel actual modal dialogs through their native button handler."""
    snapshots: list[Any] = []
    drafts: list[Any] = []
    messages: list[str] = []
    failures: list[BaseException] = []
    native_modal = api.dialog.ImpedanceDialog.ShowModal
    # Catalog network access is unrelated to reading the board or cancelling UI.
    monkeypatch.setattr(
        api.dialog.ImpedanceDialog, "_sync_catalog_count", lambda *_: None
    )
    monkeypatch.setattr(
        api.dialog.ImpedanceDialog, "_ensure_catalog_started", lambda *_: None
    )

    def message_box(message: str, *_args: Any, **_kwargs: Any) -> int:
        """Observe the error text passed by the production error presenter."""
        messages.append(message)
        return wx.OK

    def modal(dialog: Any) -> int:
        """Retain real construction, ShowModal and Cancel default processing."""
        snapshots.append(dialog.session.snapshot)
        drafts.append(dialog.config)

        def cancel() -> None:
            try:
                assert dialog.IsModal()
                assert dialog.specifications.GetItemCount() == 1
                assert len(dialog.session.snapshot.traces) == 49
                button = dialog.FindWindow(wx.ID_CANCEL)
                assert isinstance(button, wx.Button)
                event = wx.CommandEvent(wx.EVT_BUTTON.typeId, wx.ID_CANCEL)
                event.SetEventObject(button)
                assert dialog.GetEventHandler().ProcessEvent(event)
            except BaseException as error:
                failures.append(error)
                if dialog.IsModal():
                    dialog.EndModal(wx.ID_CANCEL)

        wx.CallAfter(cancel)
        result = native_modal(dialog)
        assert result == wx.ID_CANCEL
        assert dialog._closing
        assert dialog.preview_pane._closed
        return result

    monkeypatch.setattr(api.integration.wx, "MessageBox", message_box)
    monkeypatch.setattr(api.dialog.ImpedanceDialog, "ShowModal", modal)
    return snapshots, drafts, messages, failures


@pytest.mark.parametrize("entry", ["checkbox", "configure"])
@pytest.mark.parametrize("board_format", ["legacy", "current"])
def test_native_generator_toolbar_opens_cancels_and_reopens_saved_draft(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    entry: str,
    board_format: str,
) -> None:
    """Both issue #930 entry points preserve source and storage across reopening."""
    if isolated_native(request, "KICAD_GENERATOR_CONTROLS_CHILD", native="kicad"):
        return
    native = request.getfixturevalue("native_bindings")
    api = _api(monkeypatch)
    path = tmp_path / "tuning.kicad_pcb"
    with _fixture_board(native.pcbnew, path, board_format) as board:
        repository, saved, revision = _saved_draft(api, path)
        dbfile = repository.database.path
        previous_files = path.read_bytes(), dbfile.read_bytes()
        previous_board = _board_state(native.pcbnew, board)
        snapshots, drafts, messages, failures = _native_dialogs(
            api, monkeypatch, native.wx
        )

        def exercise(frame: Any, wx: Any) -> None:
            provider = _BoardProvider(native.pcbnew, board)
            controls = _controls(api, frame, provider, dbfile)
            try:
                assert controls.config == saved
                _dispatch(controls, wx, entry)
                assert not failures, failures
                assert not messages, messages
                assert len(snapshots) == 1
                assert drafts == [replace(saved, enabled=entry == "checkbox")]
                assert not controls.checkbox.GetValue()
                assert repository.load() == (saved, revision)
                _dispatch(controls, wx, "configure")
                assert not failures, failures
                assert not messages, messages
                assert len(snapshots) == 2
                assert drafts[-1] == saved
                assert snapshots[1] == snapshots[0]
            finally:
                controls.close()
            toolbar = frame.GetToolBar()
            frame.SetToolBar(None)
            toolbar.Destroy()
            pump(wx)
            reopened = _controls(api, frame, provider, dbfile)
            try:
                assert reopened.config == saved
                assert reopened.revision == revision
                assert not reopened.checkbox.GetValue()
                _dispatch(reopened, wx, "configure")
                assert not failures, failures
                assert not messages, messages
                assert len(snapshots) == 3
                assert drafts[-1] == saved
                assert snapshots[2] == snapshots[0]
                assert repository.load() == (saved, revision)
            finally:
                reopened.close()

        run_native(exercise)
        assert _board_state(native.pcbnew, board) == previous_board
        assert (path.read_bytes(), dbfile.read_bytes()) == previous_files


@pytest.mark.parametrize("entry", ["checkbox", "configure"])
def test_native_generator_lookup_failure_restores_controls_and_discards_cached_source(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    entry: str,
) -> None:
    """Reject native generator API failures without reusing an earlier source."""
    if isolated_native(request, "KICAD_GENERATOR_CONTROLS_CHILD", native="kicad"):
        return
    native = request.getfixturevalue("native_bindings")
    pcbnew = native.pcbnew
    api = _api(monkeypatch)
    path = tmp_path / "tuning.kicad_pcb"
    with _fixture_board(pcbnew, path, "legacy") as board:
        opaque_generators = any(
            not isinstance(item, pcbnew.BOARD_ITEM) for item in board.Generators()
        )
        repository, saved, revision = _saved_draft(api, path)
        dbfile = repository.database.path
        previous_files = path.read_bytes(), dbfile.read_bytes()
        snapshots, drafts, messages, failures = _native_dialogs(
            api, monkeypatch, native.wx
        )

        def exercise(frame: Any, wx: Any) -> None:
            controls = _controls(api, frame, _BoardProvider(pcbnew, board), dbfile)
            try:
                _dispatch(controls, wx, "configure")
                assert not failures, failures
                assert not messages, messages
                assert len(snapshots) == 1
                original = controls._live_snapshot()
                assert controls._live_snapshot() is original
                reader = controls._live_source_reader
                builds, hits = reader.statistics.builds, reader.statistics.hits
                failed_reads = reader.statistics.failures
                calls: list[str] = []
                with monkeypatch.context() as fault:
                    if opaque_generators:
                        native_resolve = pcbnew.BOARD.ResolveItem
                        expected_call = _GENERATOR_UUID
                        expected_failure = "resolution failed"

                        def failed_resolve(owner: Any, identifier: Any) -> Any:
                            """Fault the native UUID lookup used by opaque bindings."""
                            if str(identifier.AsString()) == _GENERATOR_UUID:
                                calls.append(_GENERATOR_UUID)
                                raise RuntimeError("tuning generator resolution failed")
                            return native_resolve(owner, identifier)

                        fault.setattr(pcbnew.BOARD, "ResolveItem", failed_resolve)
                    else:
                        native_generators = pcbnew.BOARD.Generators
                        expected_call = "Generators"
                        expected_failure = "enumeration failed"

                        def failed_generators(owner: Any) -> Any:
                            """Fault source enumeration when KiCad exposes typed items."""
                            if int(owner.this) == int(board.this):
                                calls.append("Generators")
                                raise RuntimeError(
                                    "tuning generator enumeration failed"
                                )
                            return native_generators(owner)

                        fault.setattr(pcbnew.BOARD, "Generators", failed_generators)
                    _dispatch(controls, wx, entry)
                assert calls == [expected_call]
                assert len(messages) == 1
                assert "tuning generator" in messages[0].lower()
                assert expected_failure in messages[0]
                assert not failures, failures
                assert len(snapshots) == 1
                assert not controls.checkbox.GetValue()
                assert controls.checkbox.IsEnabled()
                assert controls.configure_button.IsEnabled()
                assert reader.statistics.builds == builds
                assert reader.statistics.hits == hits
                assert reader.statistics.failures == failed_reads + 1
                assert repository.load() == (saved, revision)

                generator = board.ResolveItem(pcbnew.KIID(_GENERATOR_UUID))
                pcbnew.Cast_to_PCB_GROUP(generator).SetName(
                    "Edited after lookup failure"
                )
                messages.clear()
                _dispatch(controls, wx, "configure")
                assert not failures, failures
                assert not messages, messages
                assert len(snapshots) == 2
                assert snapshots[-1] != original
                assert drafts[-1] == saved
                assert reader.statistics.builds == builds + 1
                assert not controls.checkbox.GetValue()
                assert repository.load() == (saved, revision)
            finally:
                controls.close()

        run_native(exercise)
        assert (path.read_bytes(), dbfile.read_bytes()) == previous_files

"""Each snapshot the controls use comes from a fresh read of a board still open."""

from collections.abc import Callable
from dataclasses import replace
from functools import partial
import importlib
from pathlib import Path
from types import MethodType, SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from kicad_backend import BoardChanged
from kicad_backend.swig import SwigBackend, board_view

from .impedance_backend_support import serve_snapshots
from .test_impedance_controls import _configuration, _snapshot, harness
from .test_mainwindow_impedance_flow import runtime
from .test_schematic_autosave_close import CloseEvent, window

__all__ = ["harness", "runtime", "window"]


@pytest.fixture
def reader_api(
    harness: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    """Keep real controls and readers over a board and its views that a test holds."""
    state = SimpleNamespace(
        reads=[], guards=[], error=None, guard_error=None, action=None
    )
    harness.board.version = "initial"
    harness.board.this = 101

    def check_board(_guard: Callable[[], None]) -> None:
        """Represent the window's check that the open board is still its own."""
        state.guards.append(harness.board)
        if state.guard_error is not None:
            raise state.guard_error

    def read(output: Any) -> Any:
        """Read the board, and for a view also the open board's net classes."""
        state.reads.append(output)
        if state.error is not None:
            raise state.error
        values = [harness.pcbnew.GetBoard().version]
        if hasattr(output, "variant"):
            values += [output.variant, output.board.version]
        result = replace(_snapshot(harness), context_digest=repr(values))
        if state.action is not None:
            state.action()
        return result

    harness.parent.session.check_board = check_board
    serve_snapshots(monkeypatch, harness.integration, read)
    controls = harness.integration.ImpedanceControls(
        harness.parent, harness.toolbar, harness.backend
    )
    return SimpleNamespace(
        controls=controls,
        state=state,
        native=harness,
        changed=harness.integration.SourceSnapshotChanged,
    )


def _once(action: Callable[[], None]) -> Callable[[], None]:
    """Return a callback that runs ``action`` on its first call only."""
    return _on_call(1, action)


def test_unchanged_live_reads_reuse_the_snapshot_after_a_fresh_read(
    reader_api: SimpleNamespace,
) -> None:
    """Every use reads the board again; an equal read gives the kept snapshot."""
    api = reader_api
    first = api.controls._live_snapshot()
    for _use in range(4):
        assert api.controls._live_snapshot() is first
    assert len(api.state.reads) == 5
    assert len(api.state.guards) == 10


def test_nonvariant_live_reads_apply_the_parent_identity_guard(
    reader_api: SimpleNamespace,
) -> None:
    """An unreliable or replaced live board is rejected before it is read."""
    api = reader_api
    api.state.guard_error = ValueError("board was replaced")
    with pytest.raises(ValueError, match="board was replaced"):
        api.controls._live_snapshot()
    assert api.state.reads == []


def test_an_edited_or_unreadable_board_is_not_shown_by_the_kept_snapshot(
    reader_api: SimpleNamespace,
) -> None:
    """An edit gives a new snapshot, and a failed read gives none."""
    api = reader_api
    first = api.controls._live_snapshot()
    api.native.board.version = "edited"
    second = api.controls._live_snapshot()
    assert second != first
    api.state.error = RuntimeError("native read failed")
    with pytest.raises(RuntimeError, match="native read failed"):
        api.controls._live_snapshot()
    api.state.error = None
    assert api.controls._live_snapshot() == second


@pytest.mark.parametrize("action", ["close", "invalidate", "nested"])
def test_a_superseded_live_read_checks_no_further_native_state(
    reader_api: SimpleNamespace, action: str
) -> None:
    """A read that is closed or overtaken stops before it asks KiCad anything else."""
    api = reader_api
    api.controls._live_snapshot()
    nested: list[Any] = []
    guards = 0

    def supersede() -> None:
        nonlocal guards
        if action == "close":
            api.controls.close()
        elif action == "invalidate":
            api.controls._live_source_reader.invalidate()
        else:
            nested.append(api.controls._live_snapshot())
        guards = len(api.state.guards)

    api.state.action = _once(supersede)
    with pytest.raises(api.changed, match="owner changed"):
        api.controls._live_snapshot()
    assert len(api.state.guards) == guards
    expected = nested[0] if nested else None
    assert api.controls._live_source_reader._snapshot is expected


@pytest.mark.parametrize("path", ["live", "output"])
def test_a_board_replaced_during_a_read_is_refused(
    reader_api: SimpleNamespace, path: str
) -> None:
    """Copper from one board and net classes from another never make one snapshot."""
    api = reader_api
    read = api.controls._live_snapshot
    if path == "output":
        read = partial(api.controls.snapshot_output, _output(api))

    def replace_board() -> None:
        api.native.board.this = 404

    api.state.action = replace_board
    with pytest.raises(
        api.native.model.ValidationError, match="source board changed during reading"
    ):
        read()
    assert api.controls._live_source_reader._snapshot is None
    assert api.controls._output_source_reader._snapshot is None


@pytest.mark.parametrize(
    "change", ["close", "replacement", "refused_by_window", "invalid_variant"]
)
def test_renderer_constructor_cannot_outlive_real_source_controls(
    reader_api: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    change: str,
) -> None:
    """An unchanged capture epoch cannot authorize use of a closed/replaced board."""
    api = reader_api
    native = api.native
    captures = native.integration.CaptureSession(api.controls, tmp_path)
    snapshot = captures.snapshot()
    section = native.matching.analyze(_configuration(native), snapshot).sections[0]
    render = importlib.import_module(f"{native.integration.__package__}.render")
    original = render.open_renderer
    after_close: list[int] = []
    # The window says what to do about it, so its refusal is the one shown.
    refusal = "The PCB was replaced. Reopen JLCPCB Tools."

    def construct(*args: Any, **kwargs: Any) -> Any:
        """Change the actual source owner without invalidating the capture session."""
        candidate = original(*args, **kwargs)
        if change == "close":
            api.controls.close()
            after_close.append(len(api.state.guards))
        elif change == "replacement":
            native.board = SimpleNamespace(**vars(native.board))
            native.board.this = 202
        elif change == "refused_by_window":
            native.board.this = 202
            api.state.guard_error = native.model.ValidationError(refusal)
        else:
            native.parent._variant_controller = SimpleNamespace(
                session=SimpleNamespace(output_variant=123)
            )
        return candidate

    monkeypatch.setattr(render, "open_renderer", construct)
    try:
        with pytest.raises(
            (native.model.ValidationError, api.changed),
            match=refusal if change == "refused_by_window" else "changed|closed|Select",
        ):
            captures.preview(section)
        assert captures.renderer is None
        assert not native.renders and not captures._pending_owned
        assert len(native.renderers) == 1
        assert native.renderers[0].closed and native.renderers[0].close_calls == 1
        if after_close:
            assert len(api.state.guards) == after_close[0]
    finally:
        captures.close()


def test_a_board_replaced_at_any_identity_read_is_not_previewed(
    reader_api: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A preview refuses, or shows the board that is open when it returns."""
    native = reader_api.native
    original = native.backend.info
    calls = 0
    replace_at = 0
    refused: list[int] = []

    def info(guard: Any) -> Any:
        """Open another board just before the chosen answer."""
        nonlocal calls
        calls += 1
        if calls == replace_at:
            native.board = SimpleNamespace(**vars(native.board))
            native.board.this += 1
        return original(guard)

    def preview() -> None:
        """Preview with a new session, whose renderer must hold the open board."""
        nonlocal calls
        captures = native.integration.CaptureSession(reader_api.controls, tmp_path)
        try:
            snapshot = captures.snapshot()
            section = native.matching.analyze(
                _configuration(native), snapshot
            ).sections[0]
            calls = 0
            try:
                captures.preview(section)
            except (native.model.ValidationError, reader_api.changed):
                refused.append(replace_at)
            else:
                assert captures.renderer.open_board is native.board
        finally:
            captures.close()

    monkeypatch.setattr(native.backend, "info", info)
    preview()
    reads = calls
    assert not refused and reads > 1
    while replace_at < reads:
        replace_at += 1
        preview()
    assert refused


def _output(api: SimpleNamespace, name: str = "A") -> Any:
    """Select an output variant for fabrication, and return the view of it."""
    api.native.parent._variant_controller = SimpleNamespace(
        session=SimpleNamespace(output_variant=name)
    )
    return SimpleNamespace(board=SimpleNamespace(version="output"), variant=name)


def test_output_reads_reuse_the_snapshot_and_follow_the_open_boards_classes(
    reader_api: SimpleNamespace,
) -> None:
    """A view keeps its copper, but its net classes are the open board's."""
    api = reader_api
    view = _output(api)
    first = api.controls.snapshot_output(view)
    assert api.controls.snapshot_output(view) is first
    api.native.board.version = "different native classes"
    assert api.controls.snapshot_output(view) != first
    api.native.parent._variant_controller.session.output_variant = "B"
    with pytest.raises(ValueError, match="output variant changed"):
        api.controls.snapshot_output(view)


def test_without_a_view_the_output_is_the_open_board(
    reader_api: SimpleNamespace,
) -> None:
    """An ordinary board is plotted itself, so its live snapshot is the output's."""
    api = reader_api
    assert api.controls.snapshot_output(None) is api.controls._live_snapshot()
    assert api.state.reads == [api.controls.backend] * 2


def test_an_output_selection_changed_during_a_read_is_refused(
    reader_api: SimpleNamespace,
) -> None:
    """The selection is checked again after the read."""
    api = reader_api
    view = _output(api)

    def change_selection() -> None:
        api.native.parent._variant_controller.session.output_variant = "B"

    api.state.action = change_selection
    with pytest.raises(ValueError, match="output variant changed"):
        api.controls.snapshot_output(view)


def test_output_owner_close_invalidates_reader_before_native_release(
    reader_api: SimpleNamespace,
) -> None:
    """What depends on the view lets go of it before its board is destroyed."""
    api = reader_api
    _output(api)
    steps: list[str] = []

    class Owner:
        """Expose native lifetime ordering independently of its Python wrapper."""

        def __init__(self, name: str, _guard: Any = None) -> None:
            self.board = SimpleNamespace(version="output")
            self.variant = name
            self.closed = False

        def close(self) -> None:
            assert api.controls._output_source_reader._snapshot is None
            self.closed = True
            steps.append("native-close")

    def invalidate() -> None:
        assert api.controls._output_source_reader._snapshot is None
        steps.append("capture-invalidate")

    api.controls.backend.board_view = Owner
    output = api.native.integration.OutputBoardSession(api.controls, invalidate)
    with pytest.raises(ValueError, match="review board is not ready"):
        _ = output.output
    output.snapshot()
    view = output.view
    assert output.output is view
    assert api.controls._output_source_reader._snapshot is not None
    steps.clear()
    output.close()
    assert view.closed and output.view is None
    assert steps == ["capture-invalidate", "native-close"]


def test_a_failed_output_preparation_closes_its_view(
    reader_api: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A view whose open board fails the last check is not kept."""
    api = reader_api
    view = _output(api)
    view.close = MagicMock()
    api.controls.backend.board_view = lambda _name, _guard=None: view
    revision = api.controls._source_revision()
    monkeypatch.setattr(
        api.controls,
        "_source_revision",
        MagicMock(side_effect=[revision, ValueError("final live check failed")]),
    )
    output = api.native.integration.OutputBoardSession(api.controls, lambda: None)
    with pytest.raises(ValueError, match="final live check failed"):
        output.snapshot()
    view.close.assert_called_once_with()
    assert output.view is None


class _FreeableBoard:
    """Model a borrowed native wrapper whose allocation can disappear reentrantly."""

    def __init__(
        self, name: str, address: int, path: str, dead_reads: list[str]
    ) -> None:
        self.closed, self.name, self.this = False, name, address
        self.path, self.dead_reads = path, dead_reads
        self.version = "output"
        self.while_naming: Callable[[], None] = lambda: None
        self.while_reading: Callable[[], None] = lambda: None
        self.m_Uuid = SimpleNamespace(AsString=self._uuid)

    def __getattribute__(self, name: str) -> Any:
        """Expose use-after-free even before a getter is invoked."""
        native_names = {
            "this",
            "m_Uuid",
            "version",
            "GetFileName",
            "GetProject",
            "GetCurrentVariant",
            "GetVariantNamesForUI",
            "GetNetsByName",
            "Tracks",
            "Drawings",
            "Footprints",
            "GetFootprints",
            "Zones",
        }
        if name in native_names and object.__getattribute__(self, "closed"):
            object.__getattribute__(self, "dead_reads").append(name)
            raise AssertionError("native getter after deletion")
        return object.__getattribute__(self, name)

    def _uuid(self) -> str:
        self.while_naming()
        return "board-uuid"

    def GetFileName(self) -> str:
        self.while_reading()
        return self.path

    def GetProject(self) -> Any:
        return SimpleNamespace()

    def GetNetsByName(self) -> dict[str, Any]:
        return {}

    def GetCurrentVariant(self) -> str:
        return self.name

    def GetVariantNamesForUI(self) -> list[str]:
        self.while_reading()
        return ["< Default >"]

    def Tracks(self) -> list[Any]:
        self.while_reading()
        return []

    Drawings = Footprints = GetFootprints = Zones = Tracks


def _guarded_output_session(api: SimpleNamespace) -> tuple[Any, list[str]]:
    """Reject every simulated native access once the owning allocation is freed."""
    _output(api)
    dead_reads: list[str] = []

    class Owner:
        """Invalidate the allocation while leaving the borrowed Python wrapper alive."""

        def __init__(self, name: str, _guard: Any = None) -> None:
            self.variant = name
            self.board = _FreeableBoard(name, 303, api.native.board_path, dead_reads)

        def close(self) -> None:
            self.board.closed = True

    api.controls.backend.board_view = Owner
    output = api.native.integration.OutputBoardSession(api.controls, lambda: None)
    output.snapshot()
    return output, dead_reads


def _on_call(number: int, action: Callable[[], None]) -> Callable[[], None]:
    """Return a callback that runs ``action`` on its ``number``-th call only."""
    calls = 0

    def called() -> None:
        nonlocal calls
        calls += 1
        if calls == number:
            action()

    return called


@pytest.mark.parametrize("identity_read", [1, 2])
def test_live_board_closed_while_its_uuid_is_read_is_not_read_again(
    reader_api: SimpleNamespace, identity_read: int
) -> None:
    """The backend identifies the open board, and stops when the controls close."""
    api = reader_api
    dead_reads: list[str] = []
    board = _FreeableBoard("", 101, api.native.board_path, dead_reads)
    api.native.board = board
    api.native.pcbnew.GetMajorMinorVersion = lambda: "10.0"
    api.controls.backend = SwigBackend(api.native.pcbnew)

    def close() -> None:
        api.controls.close()
        board.closed = True

    board.while_naming = _on_call(identity_read, close)
    with pytest.raises(api.changed, match="owner changed"):
        api.controls._live_snapshot()

    assert board.closed
    assert dead_reads == []
    assert len(api.state.reads) == (0 if identity_read == 1 else 1)


def _output_over_the_live_board(
    api: SimpleNamespace,
) -> tuple[Any, _FreeableBoard, list[str]]:
    """Review output variant A over the SWIG backend's view of a live board."""
    _output(api)
    dead_reads: list[str] = []
    board = _FreeableBoard("", 101, api.native.board_path, dead_reads)
    api.native.board = board
    api.native.pcbnew.GetMajorMinorVersion = lambda: "10.0"
    api.controls.backend = SwigBackend(api.native.pcbnew)
    output = api.native.integration.OutputBoardSession(api.controls, lambda: None)
    return output, board, dead_reads


def test_a_live_board_closed_as_its_output_view_is_made_is_not_read_again(
    reader_api: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The view asks the controls' guard after its first read of the board."""
    api = reader_api
    output, board, dead_reads = _output_over_the_live_board(api)
    make_view = api.controls.backend.board_view

    def close() -> None:
        api.controls.close()
        board.closed = True

    def view(*args: Any) -> Any:
        board.while_naming = _on_call(1, close)
        return make_view(*args)

    monkeypatch.setattr(api.controls.backend, "board_view", view)
    with pytest.raises(api.changed, match="owner changed"):
        output.snapshot()

    assert board.closed
    assert dead_reads == []
    assert output.view is None


def test_an_output_view_reads_no_text_from_a_project_kicad_freed(
    reader_api: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KiCad frees the project with its board, even while the copy borrows it."""
    api = reader_api
    output, board, dead_reads = _output_over_the_live_board(api)
    clone = MagicMock()
    clone.GetCurrentVariant.return_value = "A"

    def close(_project: Any, _reference_only: bool) -> None:
        board.closed = True
        api.native.pcbnew.GetBoard = lambda: None

    clone.SetProject.side_effect = close
    monkeypatch.setattr(board_view, "_board_content", lambda *_args: "content")
    monkeypatch.setattr(board_view, "parse_board", lambda *_args: clone)

    with pytest.raises(BoardChanged):
        output.snapshot()

    clone.SynchronizeProperties.assert_not_called()
    clone._jlcpcb_release.assert_called_once_with()
    assert dead_reads == []
    assert output.view is None


def _through_the_window(api: SimpleNamespace, runtime: Any) -> Any:
    """Have the window's own board check answer impedance; return its session."""
    parent = api.native.parent
    api.native.pcbnew.GetMajorMinorVersion = lambda: "10.0"
    parent.session = runtime.PluginSession(
        runtime.SwigBackend(api.native.pcbnew),
        parent,
        None,
        check=MethodType(runtime.JLCPCBTools._check_variants, parent),
    )
    return parent.session


@pytest.mark.parametrize("path", ["live", "output", "renderer"])
def test_the_windows_board_check_stops_once_the_controls_close(
    reader_api: SimpleNamespace, runtime: Any, tmp_path: Path, path: str
) -> None:
    """KiCad can release the board whenever the window's check or impedance reads it.

    Neither reads it or asks KiCad for it after that. The check stops for the
    controls' sake, not the board's, so the board is not refused to the rest
    of the plugin.
    """
    api = reader_api
    native = api.native
    if path == "output":
        output = _output(api)

    def read_closing_at(stop: int) -> tuple[Any, int]:
        """Close inside one read of the board; return the refusal and the count."""
        dead_reads: list[str] = []
        board = _FreeableBoard("", 101, native.board_path, dead_reads)
        native.board = board

        def get_board() -> Any:
            if board.closed:
                dead_reads.append("GetBoard")
            return board

        native.pcbnew.GetBoard = get_board
        session = _through_the_window(api, runtime)
        controls = native.integration.ImpedanceControls(
            native.parent, native.toolbar, session.backend
        )
        captures = native.integration.CaptureSession(controls, tmp_path)
        read: Callable[[], Any] = controls._live_snapshot
        if path == "output":
            read = partial(controls.snapshot_output, output)
        elif path == "renderer":
            snapshot = captures.snapshot()
            section = native.matching.analyze(
                _configuration(native), snapshot
            ).sections[0]
            read = partial(captures.preview, section)
        reads = 0

        def on_read() -> None:
            nonlocal reads
            reads += 1
            if reads == stop:
                controls.close()
                board.closed = True

        board.while_naming = board.while_reading = on_read
        refusal = None
        try:
            read()
        except (native.model.ValidationError, api.changed) as error:
            refusal = error
        finally:
            captures.close()
        assert dead_reads == [], f"closed in read {stop}"
        assert not session.lock.tripped
        return refusal, reads

    refusal, total = read_closing_at(0)
    assert refusal is None and total > 1
    for stop in range(1, total + 1):
        refusal, reads = read_closing_at(stop)
        assert refusal is not None and reads == stop


@pytest.mark.parametrize("nested_revision", [False, True])
@pytest.mark.parametrize("boundary", ["read", "window_check"])
def test_an_output_closed_during_its_read_is_not_read_again(
    reader_api: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    nested_revision: bool,
    boundary: str,
) -> None:
    """The view can be closed, or replaced by a newer one, while it is being read."""
    api = reader_api
    output, dead_reads = _guarded_output_session(api)
    view = output.view
    nested: list[Any] = []

    def close_or_replace() -> None:
        output.close()
        if nested_revision:
            replacement = api.native.integration.OutputBoardSession(
                api.controls, lambda: None
            )
            nested.append(replacement)
            nested.append(replacement.snapshot())

    if boundary == "read":
        api.state.action = _once(close_or_replace)
    else:
        session = api.native.parent.session
        window_check = session.check_board
        # The second check is the one after the read.
        closing = _on_call(2, close_or_replace)

        def close_from_window_check(guard: Callable[[], None]) -> None:
            window_check(guard)
            closing()

        monkeypatch.setattr(session, "check_board", close_from_window_check)
    try:
        with pytest.raises(api.changed, match="owner changed"):
            api.controls.snapshot_output(view)
        assert view.board.closed and dead_reads == []
        if nested_revision:
            assert api.controls._output_source_reader._snapshot is nested[1]
            assert api.controls.snapshot_output(nested[0].view) is nested[1]
        else:
            assert api.controls._output_source_reader._snapshot is None
    finally:
        if nested:
            nested[0].close()


def test_controls_close_discards_owned_snapshots_and_rejects_later_reads(
    reader_api: SimpleNamespace,
) -> None:
    """Frame teardown cannot leave a reader available to queued callbacks."""
    api = reader_api
    api.controls._live_snapshot()
    api.controls.close()
    reads = len(api.state.reads)
    for _attempt in range(2):
        with pytest.raises(ValueError, match="closed"):
            api.controls._live_snapshot()
    assert len(api.state.reads) == reads
    assert api.controls._live_source_reader._snapshot is None
    assert api.controls._output_source_reader._snapshot is None


def test_prepared_source_keeps_the_failure_to_read_it(
    reader_api: SimpleNamespace,
) -> None:
    """A snapshot kept from before cannot stand for a board that can't be read."""
    api = reader_api
    api.controls._live_snapshot()
    api.state.error = RuntimeError("prepared source failed")
    prepared = api.controls.prepared_source_revision()
    assert prepared.error is api.state.error and prepared.revision is None


@pytest.mark.parametrize("refused", ["board", "variant"])
def test_a_refused_board_or_variant_is_not_a_prepared_source(
    reader_api: SimpleNamespace, refused: str
) -> None:
    """Only a failure to read the copper leaves the settings open to a reset."""
    api = reader_api
    if refused == "board":
        api.state.guard_error = ValueError("board was replaced")
    else:
        _output(api, name=None)
    with pytest.raises(ValueError, match="replaced|Select an available"):
        api.controls.prepared_source_revision()


@pytest.mark.parametrize("stopped", ["refused", "replaced", "overtaken"])
def test_a_board_refused_during_the_read_is_not_a_prepared_source(
    reader_api: SimpleNamespace, stopped: str
) -> None:
    """The settings are open to a reset only while the board is still the one read."""
    api = reader_api

    def stop() -> None:
        if stopped == "refused":
            api.state.guard_error = ValueError("database is locked")
        elif stopped == "replaced":
            api.native.board.this = 404
        else:
            api.controls._live_source_reader.invalidate()

    api.state.action = _once(stop)
    refusals = (ValueError, api.changed)
    with pytest.raises(refusals, match="is locked|changed during reading"):
        api.controls.prepared_source_revision()


def test_captures_are_not_reused_for_an_output_that_changed(
    reader_api: SimpleNamespace,
) -> None:
    """The report would show what the files no longer hold."""
    api = reader_api
    plan = SimpleNamespace(snapshot=api.controls._live_snapshot())
    assert api.controls.export_capture_options(plan, None)
    api.native.board.version = "edited"
    with pytest.raises(ValueError, match="changed before capture reuse"):
        api.controls.export_capture_options(plan, None)


def test_accepted_frame_close_releases_readers_after_retryable_save(
    window: Any,
) -> None:
    """A veto leaves source readers usable; successful teardown closes them once."""
    closed: list[bool] = []
    window._impedance = SimpleNamespace(close=lambda: closed.append(window._closing))
    window.export_to_schematic.side_effect = [False, True]
    first = CloseEvent()
    window.quit_dialog(first)
    assert first.vetoed and not closed
    window.quit_dialog(CloseEvent())
    window.quit_dialog(CloseEvent())
    assert closed == [True]

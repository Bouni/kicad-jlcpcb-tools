"""Keep final omission decisions consistent with staged variant publication."""

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from copy import deepcopy
import importlib
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from zipfile import ZipFile

import pytest

from .fabrication_test_support import Point, modules
from .test_impedance_controls import harness
from .test_impedance_generation_recovery import _choices
from .test_impedance_output_variant import _approve, _variant_controls
from .test_mainwindow_impedance_flow import _reports, _window, runtime
from .variant_data_support import session_module
from .variant_native_support import Snapshot, State, backend_api

__all__ = ["harness", "modules", "runtime"]


def _generation(
    harness: SimpleNamespace,
    runtime: Any,
    modules: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    variant_name: str = "A",
) -> SimpleNamespace:
    """Compose real controls, variant session, exporter, archive and publication."""
    controls, state = _variant_controls(harness, monkeypatch)
    state.assembly = Snapshot((), ("", "A", "B"))
    state.origin = Point(0, 0)
    state.live.Footprints = lambda: ()
    state.live.GetDesignSettings = lambda: SimpleNamespace(
        GetAuxOrigin=lambda: state.origin
    )
    cache = SimpleNamespace(
        get_output_variant=lambda: variant_name,
        ensure_current_board=lambda: None,
        set_output_variant=MagicMock(),
    )
    plugin = SimpleNamespace(lock=backend_api.BoardLock(), check_board=lambda: None)
    adapter = SimpleNamespace(board=state.live, lock=plugin.lock)

    class Session(session_module.VariantSession):
        """A session whose board reads as the generation's assembly."""

        def read(self) -> Any:
            return state.assembly

    state.session = Session(plugin, cache, adapter)
    harness.parent._variant_controller.session = state.session
    harness.modal_result = harness.wx.ID_OK
    harness.modal_action = lambda dialog: _approve(harness, dialog)
    controls.on_configure(None)
    assert not harness.errors
    original_config = deepcopy(harness.database.record)
    window, steps = _window(runtime)
    window.pcbnew = harness.pcbnew
    window._legacy_board = lambda: state.live
    window._impedance = controls
    controls.parent = window
    owner = harness.parent.fabrication.copy_variant_board
    exporter = modules.fabrication.Fabrication(window, state.live)
    window.fabrication = exporter
    exporter.copy_variant_board = owner
    exporter.variant_name = variant_name
    public = {key: Path(value) for key, value in exporter.get_artifact_paths().items()}
    with ZipFile(public["gerber_zip"], "w") as archive:
        archive.writestr("previous.gbr", "previous copper")
        archive.writestr("Required_impedance_control.xlsx", "previous workbook")
        archive.writestr("Required_impedance_control.html", "previous HTML")
    for key in ("cpl_csv", "bom_csv"):
        public[key].write_bytes(b"previous CSV\n")
    result = SimpleNamespace(
        controls=controls,
        window=window,
        exporter=exporter,
        state=state,
        steps=steps,
        public=public,
        previous={key: path.read_bytes() for key, path in public.items()},
        original_config=original_config,
        counter=0,
        unavailable=False,
        failure_stage="late",
        after_archive=None,
        archives=[],
        staging=[],
        report_scratch=[],
        post_archives=[],
    )

    def begin(corrections: Any) -> None:
        snapshot, selected = state.session.begin_generation()
        exporter.begin_generation(
            snapshot, selected, corrections, state.session.validate_generation
        )
        result.staging.append(Path(exporter._generation.directory.name))
        if result.failure_stage == "early":
            result.unavailable = True

    def end() -> None:
        try:
            exporter.abort_generation()
        finally:
            state.session.end_generation()
            window.generate_button.Enable(True)

    window._variant_controller = SimpleNamespace(
        session=state.session, begin_generation=begin, end_generation=end
    )
    read = harness.database.load_config

    def load(board_id: str) -> Any:
        if result.unavailable:
            raise sqlite3.OperationalError("impedance settings temporarily locked")
        return read(board_id)

    monkeypatch.setattr(harness.database, "load_config", load)
    monkeypatch.setattr(
        runtime, "ImpedanceStorageError", harness.integration.ImpedanceStorageError
    )
    monkeypatch.setattr(
        runtime, "ImpedanceValidationError", harness.model.ValidationError
    )
    # Both isolated modules must use the same actual archive entry type.
    monkeypatch.setattr(runtime, "ArchiveEntry", modules.fabrication.ArchiveEntry)

    def plot(_layers: Any) -> None:
        Path(exporter.gerberdir, "current.gbr").write_bytes(b"current copper")

    def drill() -> None:
        Path(exporter.gerberdir, "current.drl").write_bytes(b"current drills")

    monkeypatch.setattr(exporter, "generate_geber", plot)
    monkeypatch.setattr(exporter, "generate_excellon", drill)
    monkeypatch.setattr(exporter, "fill_zone_regions", lambda: [])
    generate_bom = exporter.generate_bom

    def bom() -> None:
        generate_bom()
        if result.failure_stage == "late":
            result.unavailable = True

    monkeypatch.setattr(exporter, "generate_bom", bom)
    make_archive = exporter.zip_gerber_excellon

    def archive(entries: Any = ()) -> Path:
        path = make_archive(entries)
        with ZipFile(path) as contents:
            result.archives.append(tuple(contents.namelist()))
        if result.after_archive is not None:
            result.after_archive()
        return path

    monkeypatch.setattr(exporter, "zip_gerber_excellon", archive)

    def export(
        _plan: Any, _board: Any, _pcbnew: Any, scratch: Path, **_options: Any
    ) -> Any:
        result.report_scratch.append(scratch)
        reports = _reports(scratch)
        if result.failure_stage == "after_render":
            result.unavailable = True
        return reports

    monkeypatch.setattr(runtime, "export_impedance_reports", export)

    @contextmanager
    def counter(*, expected_count: int) -> Iterator[int]:
        assert expected_count == result.counter
        yield result.counter + 1
        result.counter += 1

    window.store.generation_publication_lock = nullcontext
    window.store.generation_counter_transaction = counter
    window.store.get_generation_count.side_effect = lambda: result.counter

    def hook(stage: str, *_args: Any, **_kwargs: Any) -> bool:
        if stage == "post":
            with ZipFile(public["gerber_zip"]) as archive:
                result.post_archives.append(tuple(archive.namelist()))
            assert result.counter > 0
        return True

    window.run_generate_hook.side_effect = hook

    def generate() -> None:
        with owner(state.session.output_variant) as output_board:
            exporter.get_report_board = lambda: output_board
            runtime.JLCPCBTools.generate_fabrication_data(window)

    result.generate = generate
    return result


def _assert_released(generation: SimpleNamespace) -> None:
    """Every exit releases real exporter staging and the session generation lock."""
    assert not generation.state.session.generating
    assert generation.exporter.output_snapshot is None
    assert all(not path.exists() for path in generation.staging)
    assert all(not path.exists() for path in generation.report_scratch)
    assert generation.window.generate_button.Enable.call_args.args == (True,)


@pytest.mark.parametrize("variant_name", ["", "A"], ids=["default", "named"])
@pytest.mark.parametrize("action", ["omit", "cancel", "close", "retry"])
def test_late_storage_choice_controls_published_variant_contents(
    harness: SimpleNamespace,
    runtime: Any,
    modules: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    variant_name: str,
    action: str,
) -> None:
    """Final choices affect real archives and bookkeeping without changing saved intent."""
    generation = _generation(harness, runtime, modules, monkeypatch, variant_name)
    selection = {"omit": 2, "cancel": 0, "close": -1, "retry": 1}[action]

    def recover() -> None:
        generation.unavailable = False

    dialogs = _choices(harness, monkeypatch, [selection], recover)
    generation.generate()
    assert len(dialogs) == 1 and dialogs[0].destroyed
    assert (
        "Validating controlled-impedance review before publication" in generation.steps
    )
    assert harness.database.record == generation.original_config
    assert generation.controls.config.enabled
    generation.window.logger.exception.assert_not_called()
    runtime.wx.MessageBox.assert_not_called()
    _assert_released(generation)
    assert set(generation.archives[0]) == {
        "current.gbr",
        "current.drl",
        "Required_impedance_control.xlsx",
        "Required_impedance_control.html",
    }
    if action in {"cancel", "close"}:
        assert generation.counter == 0
        assert not generation.post_archives
        assert {
            key: path.read_bytes() for key, path in generation.public.items()
        } == generation.previous
        return
    expected = {"current.gbr", "current.drl"}
    if action == "retry":
        expected.update(
            {"Required_impedance_control.xlsx", "Required_impedance_control.html"}
        )
    assert (
        "Validating controlled-impedance captures before publication"
        in generation.steps
    ) == (action == "retry")
    with ZipFile(generation.public["gerber_zip"]) as archive:
        assert set(archive.namelist()) == expected
        assert archive.testzip() is None
        assert archive.read("current.gbr") == b"current copper"
        assert archive.read("current.drl") == b"current drills"
    assert generation.counter == 1
    assert [set(names) for names in generation.post_archives] == [expected]
    assert generation.public["bom_csv"].read_bytes() != generation.previous["bom_csv"]
    assert generation.public["cpl_csv"].read_bytes() != generation.previous["cpl_csv"]


@pytest.mark.parametrize(
    "failure",
    [
        "rebuild",
        "save_as",
        "registry",
        "native_identity",
        "geometry",
        "assembly",
        "publication",
    ],
)
def test_late_omission_rebuild_reverification_and_publication_fail_closed(
    harness: SimpleNamespace,
    runtime: Any,
    modules: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    """Changed identity/source or failed output cannot publish a rebuilt omission."""
    generation = _generation(harness, runtime, modules, monkeypatch)
    _choices(
        harness,
        monkeypatch,
        [2],
        lambda: setattr(generation, "unavailable", False),
    )

    def after_archive() -> None:
        if len(generation.archives) != 2:
            return
        assert set(generation.archives[-1]) == {"current.gbr", "current.drl"}
        if failure == "save_as":
            harness.board_path += ".renamed"
        elif failure == "registry":
            harness.database.current = False
        elif failure == "native_identity":
            monkeypatch.setattr(
                generation.state.live,
                "GetFileName",
                MagicMock(side_effect=RuntimeError("native PCB unavailable")),
            )
        elif failure == "geometry":
            generation.state.origin = Point(5, 10)
        elif failure == "assembly":
            generation.state.assembly = Snapshot(
                tuple(State("new", "R2", name) for name in ("", "A", "B"))
            )

    generation.after_archive = after_archive
    build = modules.fabrication.build_archive

    def build_or_fail(destination: Path, entries: Any) -> Path:
        if failure == "rebuild" and len(generation.archives) == 1:
            raise OSError("rebuilding ZIP failed")
        return build(destination, entries)

    monkeypatch.setattr(modules.fabrication, "build_archive", build_or_fail)
    archive_module = importlib.import_module(
        modules.fabrication.artifact_publication.__module__
    )
    replace_file = archive_module.os.replace
    published_zip: list[bytes] = []

    def replace_or_fail(source: Any, destination: Any) -> None:
        if (
            failure == "publication"
            and Path(destination) == generation.public["cpl_csv"]
            and Path(source).parent in generation.staging
        ):
            published_zip.append(generation.public["gerber_zip"].read_bytes())
            raise OSError("publishing CPL failed")
        replace_file(source, destination)

    monkeypatch.setattr(archive_module.os, "replace", replace_or_fail)
    generation.generate()
    assert generation.counter == 0
    assert not generation.post_archives
    assert {
        key: path.read_bytes() for key, path in generation.public.items()
    } == generation.previous
    generation.window.logger.exception.assert_called_once()
    runtime.wx.MessageBox.assert_called_once()
    message = runtime.wx.MessageBox.call_args.args[0]
    if failure == "rebuild":
        assert "rebuilding ZIP failed" in message
        assert len(generation.archives) == 1
    else:
        assert len(generation.archives) == 2
    if failure == "publication":
        assert "publishing CPL failed" in message
        assert published_zip and published_zip[0] != generation.previous["gerber_zip"]
    elif failure == "geometry":
        assert "auxiliary origin changed" in message
    elif failure == "assembly":
        assert "variants changed during generation" in message
    elif failure in {"save_as", "registry", "native_identity"}:
        assert "Validating PCB identity after report omission" in message
        assert {
            "save_as": "PCB filename changed",
            "registry": "registration changed",
            "native_identity": "PCB identity is unavailable",
        }[failure] in message
    assert harness.database.record == generation.original_config
    assert not list(Path(generation.exporter.outputdir).glob(".jlcpcb-recovery-*"))
    _assert_released(generation)


@pytest.mark.parametrize("failure_stage", ["early", "after_render"])
def test_earlier_omission_rechecks_identity_after_archive_creation(
    harness: SimpleNamespace,
    runtime: Any,
    modules: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
) -> None:
    """The final omitted-output guard also covers decisions made before packaging."""
    generation = _generation(harness, runtime, modules, monkeypatch)
    generation.failure_stage = failure_stage
    dialogs = _choices(
        harness,
        monkeypatch,
        [2],
        lambda: setattr(generation, "unavailable", False),
    )
    generation.after_archive = lambda: setattr(harness.database, "current", False)
    generation.generate()
    assert len(dialogs) == 1
    assert len(generation.archives) == 1
    assert set(generation.archives[0]) == {"current.gbr", "current.drl"}
    assert generation.counter == 0
    assert not generation.post_archives
    assert {
        key: path.read_bytes() for key, path in generation.public.items()
    } == generation.previous
    generation.window.logger.exception.assert_called_once()
    message = runtime.wx.MessageBox.call_args.args[0]
    assert "Validating PCB identity after report omission" in message
    assert "registration changed" in message
    assert harness.database.record == generation.original_config
    _assert_released(generation)


@pytest.mark.parametrize("reopen", [False, True], ids=["same_window", "reopened"])
def test_late_omission_preserves_reports_for_the_next_generation(
    harness: SimpleNamespace,
    runtime: Any,
    modules: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    reopen: bool,
) -> None:
    """Omission never replaces saved enabled settings or survives a new invocation."""
    generation = _generation(harness, runtime, modules, monkeypatch)
    dialogs = _choices(
        harness,
        monkeypatch,
        [2],
        lambda: setattr(generation, "unavailable", False),
    )
    generation.generate()
    assert generation.counter == 1
    assert set(generation.post_archives[-1]) == {"current.gbr", "current.drl"}
    assert harness.database.record == generation.original_config
    generation.failure_stage = "none"
    if reopen:
        controls = harness.integration.ImpedanceControls(
            generation.window, harness.toolbar
        )
        controls.attach_store(harness.store)
        generation.window._impedance = controls
        assert controls.config.enabled
    generation.generate()
    assert len(dialogs) == 1
    assert generation.counter == 2
    assert set(generation.post_archives[-1]) == {
        "current.gbr",
        "current.drl",
        "Required_impedance_control.xlsx",
        "Required_impedance_control.html",
    }
    assert harness.database.record == generation.original_config
    generation.window.logger.exception.assert_not_called()
    runtime.wx.MessageBox.assert_not_called()
    _assert_released(generation)

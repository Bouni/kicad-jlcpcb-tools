"""Exercise read-only command-line export of saved controlled-impedance reviews."""

from contextlib import closing
from dataclasses import replace
import importlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from .test_impedance_controls import PNG, Store, _configuration, _snapshot, harness
from .test_impedance_report_pipeline import _html_images, _media, _png

__all__ = ["harness"]


@pytest.fixture
def project(
    harness: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    """Use real settings, review checks and writers with a mutable native board."""
    api = harness
    api.backend.pcbnew = api.pcbnew
    api.database_path = Path(api.board_path).parent / "jlcpcb" / "project.db"
    api.board.context = "prepared"
    api.pixels = PNG
    package = api.integration.__package__
    adapter = importlib.import_module(f"{package}.pcbnew_adapter")
    renderer = importlib.import_module(f"{package}.render").SectionRenderer

    def snapshot(board: Any, provider: Any, *, netclass_source: Any = None) -> Any:
        assert provider is api.pcbnew
        if board is not api.board:
            assert netclass_source is api.board
        return replace(_snapshot(api), context_digest=board.context)

    def view(name: str, _guard: Any = None) -> SimpleNamespace:
        copy = SimpleNamespace(
            GetFileName=api.board.GetFileName,
            GetCurrentVariant=lambda: name,
            context=api.board.context,
        )
        return SimpleNamespace(board=copy, close=lambda: None)

    def render(self: Any, _section: Any, destination: Path, **_dimensions: int) -> Path:
        assert not self.closed
        destination.write_bytes(api.pixels)
        return destination

    monkeypatch.setattr(adapter, "snapshot_board", snapshot)
    monkeypatch.setattr(renderer, "render", render)
    monkeypatch.setattr(api.backend, "board_view", view)
    return api


def _save_review(api: SimpleNamespace, variant: Optional[str] = None) -> None:
    """Save a GUI review with actual capture evidence through Configure's callback."""
    tracking = importlib.import_module(f"{api.integration.__package__}.review_tracking")
    if variant is not None:
        api.parent._variant_controller = SimpleNamespace(
            session=SimpleNamespace(output_variant=variant)
        )

    def approve(dialog: Any) -> None:
        config = _configuration(api, enabled=True)
        analysis = api.matching.analyze(config, dialog.snapshot)
        (section,) = analysis.sections
        capture = dialog.guarded_preview(section)
        digest = tracking.capture_fingerprint(
            tracking.source_fingerprint(dialog.snapshot),
            config.specifications[0],
            section,
            capture.sha256,
        )
        dialog.config = replace(
            config,
            reviewed_digest=analysis.digest,
            included_section_ids=(section.section_id,),
            reviewed_captures=((section.section_id, digest),),
        )

    api.modal_action = approve
    api.modal_result = api.wx.ID_OK
    with closing(
        api.integration.ImpedanceControls(api.parent, api.toolbar, api.backend)
    ) as controls:
        controls.attach_store(Store(api.database_path))
        assert controls.on_configure(None), api.errors


@pytest.mark.parametrize("variant", [None, "", "Lite"])
def test_relocated_review_generates_both_reports_without_ui_or_writes(
    project: SimpleNamespace, tmp_path: Path, variant: Optional[str]
) -> None:
    """A fresh export renders the actual ordinary, Default or named plot board."""
    api = project
    _save_review(api, variant)
    before = api.database_path.read_bytes()
    moved = tmp_path / "checkout"
    moved.mkdir()
    api.board_path = str(Path(api.board_path).rename(moved / "board.kicad_pcb"))
    api.database_path.parent.rename(moved / "jlcpcb")
    db = moved / "jlcpcb" / "project.db"
    fabrication = SimpleNamespace()
    plotted = api.board
    if variant is not None:
        plotted = api.backend.board_view(variant).board
        fabrication.get_report_board = lambda: plotted
    with closing(
        api.integration.ImpedanceExport.for_project(api.backend, db, variant)
    ) as export:
        plan = export.preflight(2)
        assert plan is not None
        reports = export.export_reports(plan, fabrication, 2, tmp_path)
        export.verify_current(plan, 2)
        export.verify_export(plan, reports)
        assert api.renderers[-1].board is plotted
        assert _media(reports.workbook) == _html_images(reports.html_report) == [PNG]
        api.palette = "changed"
        with pytest.raises(api.model.ValidationError, match="appearance changed"):
            export.verify_export(plan, reports)
        api.palette = "original-palette"
        plotted.context = "changed since capture"
        with pytest.raises(api.model.ValidationError, match="report output changed"):
            export.verify_export(plan, reports)
    assert len(api.toolbar_controls) == 3 and len(api.dialogs) == 1
    assert all(renderer.closed for renderer in api.renderers)
    assert db.read_bytes() == before


def test_export_rejects_different_output_variant_and_changed_pixels(
    project: SimpleNamespace, tmp_path: Path
) -> None:
    """The variant and pixels remain part of saved consent in unattended use."""
    api = project
    _save_review(api, "Lite")
    open_export = api.integration.ImpedanceExport.for_project
    with (
        closing(open_export(api.backend, api.database_path, "")) as export,
        pytest.raises(api.model.ValidationError, match="review"),
    ):
        export.preflight(2)
    api.pixels = _png(800, 420, color=b"xyz")
    fabrication = SimpleNamespace(
        get_report_board=lambda: api.backend.board_view("Lite").board
    )
    with closing(open_export(api.backend, api.database_path, "Lite")) as export:
        plan = export.preflight(2)
        with pytest.raises(api.model.ValidationError, match="image changed"):
            export.export_reports(plan, fabrication, 2, tmp_path)
    assert not list(tmp_path.glob("Required_impedance_control.*"))


def test_unused_settings_are_read_only_and_concurrent_enable_is_detected(
    project: SimpleNamespace,
) -> None:
    """A board without an entry stays unregistered until the GUI saves one."""
    api = project
    open_export = api.integration.ImpedanceExport.for_project
    with closing(open_export(api.backend, api.database_path, None)) as export:
        assert export.preflight(None) is None
        export.verify_disabled()
        assert not api.database_path.parent.exists()
        _save_review(api)
        with pytest.raises(
            api.model.ValidationError, match="changed during generation"
        ):
            export.verify_disabled()


def test_preflight_refuses_an_unreadable_project_without_prompting(
    project: SimpleNamespace,
) -> None:
    """Unreadable storage cannot silently become a disabled configuration."""
    api = project
    api.database_path.parent.mkdir()
    api.database_path.write_bytes(b"not a database")
    open_export = api.integration.ImpedanceExport.for_project
    with (
        closing(open_export(api.backend, api.database_path, None)) as export,
        pytest.raises(api.integration.ImpedanceStorageError),
    ):
        export.preflight(2)
    assert not api.toolbar_controls and not api.dialogs and not api.errors
    assert api.database_path.read_bytes() == b"not a database"


def test_enabled_draft_cannot_be_exported_or_ignored(project: SimpleNamespace) -> None:
    """Older KiCad must reject enabled intent, and KiCad 10 must require review."""
    api = project
    database = api.integration.ImpedanceDatabase(api.database_path)
    repository = api.integration.ImpedanceRepository(
        database, database.resolve_board(api.board_path)
    )
    repository.save(_configuration(api, enabled=True), 0)
    before = api.database_path.read_bytes()
    open_export = api.integration.ImpedanceExport.for_project
    api.backend.set_kicad("9.0")
    with (
        closing(open_export(api.backend, api.database_path, None)) as export,
        pytest.raises(api.integration.NeedsNewerKiCad),
    ):
        export.preflight(None)
    api.backend.set_kicad("10.0")
    with (
        closing(open_export(api.backend, api.database_path, None)) as export,
        pytest.raises(api.model.ValidationError, match="review"),
    ):
        export.preflight(None)
    assert not api.toolbar_controls and not api.dialogs and not api.errors
    assert api.database_path.read_bytes() == before

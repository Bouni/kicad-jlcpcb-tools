"""Regenerate a saved GUI impedance review in a separate KiCad 10 process."""

from contextlib import closing
from io import BytesIO
from pathlib import Path
import shutil
from types import SimpleNamespace
from typing import Any
from zipfile import ZipFile

import pytest

from impedance.board_copy import NativeBoardOwner
from impedance.model import Config, LayerSettings, Specification
from impedance.palette import read_theme_context
from impedance.service import ExportPlan
from scripts.linux_native_impedance_smoke import (
    configure_palette,
    dialog_capture_session,
    event,
    modal,
    stock_button,
    wait_for_preview,
)
from scripts.native_impedance_workflow import (
    HTML,
    WORKBOOK,
    approve_spacing_review,
    check_generated_archive,
    check_spacing_report,
    select_spacing_preview,
    wait_until,
    workbook_preview_indexes,
)
from tests.native_kicad_support import native_bindings, requires_native_plotting
from tests.test_cli_native import _contents, _generate
from tests.test_impedance_golden_native import _child_process, _track

pytestmark = [
    pytest.mark.native_kicad,
    pytest.mark.kicad10_impedance,
    requires_native_plotting,
]
__all__ = ["native_bindings"]
ROOT = Path(__file__).resolve().parents[1]


def _route_pair(pcbnew: Any, path: Path) -> None:
    """Give the golden variant board a 0.30 mm gap against a 0.20 mm target."""
    source = ROOT / "tests/golden/variants/variants.kicad_pcb"
    board = pcbnew.PCB_IO_KICAD_SEXPR().LoadBoard(str(source), None)
    with NativeBoardOwner(board, pcbnew.BOARD.__swig_destroy__):
        board.SetFileName(str(path))
        _track(pcbnew, board, "USB_P", (2, 14), (22, 14))
        _track(pcbnew, board, "USB_N", (2, 14.55), (22, 14.55))
        pcbnew.PCB_IO_MGR.Save(pcbnew.PCB_IO_MGR.KICAD_SEXP, str(path), board)


def _review_lite(
    bindings: SimpleNamespace, path: Path, scratch: Path
) -> tuple[ExportPlan, bytes]:
    """Paint and approve the actual variant captures, then reopen saved intent."""
    from impedance.dialog import ImpedanceDialog

    pcbnew, wx, app = bindings.pcbnew, bindings.wx, bindings.app
    scratch.mkdir()
    spec = Specification(
        "usb",
        "USB pair",
        "90",
        "differential",
        "Default",
        (LayerSettings("F.Cu", ("B.Cu",), 200_000),),
    )
    board = pcbnew.LoadBoard(str(path))
    with dialog_capture_session(board, pcbnew, wx, scratch) as captures:
        controls = captures.controls
        controls.parent._variant_controller = SimpleNamespace(
            session=SimpleNamespace(output_variant="Lite")
        )
        controls.attach_store(SimpleNamespace(dbfile=path.parent / "jlcpcb/project.db"))
        dialog = ImpedanceDialog(
            None,
            Config(enabled=True, specifications=(spec,)),
            captures.snapshot(),
            preview=captures.preview,
            refresh_snapshot=captures.snapshot,
            verify_snapshot=captures.verify,
            verify_captures=captures.verify_captures,
            verify_spacing_captures=captures.verify_spacing_captures,
            prepare_capture=captures.prepare,
            appearance_context=lambda: (
                read_theme_context(controls.backend.settings_dir()),
                "Lite",
            ),
            fetch_stackup_catalog=lambda *_args, **_kwargs: (),
            save_config=controls._save,
        )

        reviewed = []

        def approve() -> None:
            pane = dialog.preview_pane
            wait_for_preview(app, pane)
            assert dialog.session.pending_spacing_reviews
            for entry in dialog.session.spacing_entries:
                select_spacing_preview(pane, entry)
                wait_for_preview(app, pane, expected_index=pane.entries.index(entry))
                app.Yield()
                approve_spacing_review(
                    app, wx, dialog, dialog.spacing_approve_button, entry
                )
            for index in workbook_preview_indexes(pane).values():
                pane.select(index)
                wait_for_preview(app, pane, expected_index=index)
                reviewed.append(pane._capture.data)
            wait_until(
                app, dialog.approve_button.IsEnabled, "Workbook approval unavailable"
            )
            event(wx, dialog.approve_button, wx.EVT_BUTTON)
            assert dialog.session.approved, dialog.status.GetValue()
            event(wx, stock_button(dialog, wx.ID_OK), wx.EVT_BUTTON)

        assert modal(wx, dialog, approve) == wx.ID_OK
        plan = controls.preflight(2)
        assert plan is not None and plan.config.reviewed_captures
        (image,) = reviewed
        return plan, image


def _check_reports(archive: Path, plan: ExportPlan, reviewed: bytes) -> None:
    """Check the reviewed PNGs, diagnostic HTML and the declared vendor dimensions."""
    from impedance._vendor.openpyxl import load_workbook

    assert check_generated_archive(archive, enabled=True)["workbook_images"] == 1
    with ZipFile(archive) as bundle:
        workbook = bundle.read(WORKBOOK)
        check_spacing_report(
            bundle.read(HTML).decode("utf-8"),
            plan.config,
            plan.snapshot,
            plan.sections,
            require_spacing_reviews=True,
            workbook_bytes=workbook,
        )
    with ZipFile(BytesIO(workbook)) as contents:
        (image,) = (
            name for name in contents.namelist() if name.startswith("xl/media/")
        )
        assert contents.read(image) == reviewed
    with closing(load_workbook(BytesIO(workbook), read_only=True)) as book:
        # The vendor form uses mils. The measured anomaly belongs only in the HTML.
        assert list(book.active.iter_rows(min_row=2, max_col=7, values_only=True)) == [
            ("L1", "L2", "Differential Pair (Non coplanar)", 9.8425, None, 7.874, 90)
        ]


def test_cli_reopens_approved_variant_in_another_checkout(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Accept only the reviewed output and retain the previous complete bundle on error."""
    if not _child_process(request, tmp_path, monkeypatch):
        return
    bindings = request.getfixturevalue("native_bindings")
    project = tmp_path / "review"
    project.mkdir()
    path = project / "variants.kicad_pcb"
    _route_pair(bindings.pcbnew, path)
    plan, reviewed = _review_lite(bindings, path, tmp_path / "previews")
    checkout = tmp_path / "fresh checkout"
    checkout.mkdir()
    shutil.copy2(path, checkout)
    output = tmp_path / "artifacts"

    def generate(variant: str, *options: str, expected: int = 0) -> str:
        inputs = _contents(checkout)
        result = _generate(
            checkout / path.name,
            output,
            "--variant",
            variant,
            "--no-drc",
            "--allow-warnings",
            "--no-corrections",
            "--require-impedance",
            *options,
            timeout=15,
        )
        assert result.returncode == expected, result.stdout
        assert _contents(checkout) == inputs
        return result.stdout.lower()

    # A checkout of the board alone has no saved approval.
    assert "impedance" in generate("Lite", expected=1)
    assert not _contents(output)
    shutil.copytree(project, checkout, dirs_exist_ok=True)
    generate("Lite", "--check-only")
    assert not _contents(output)
    generate("Lite")
    _check_reports(output / "GERBER-variants--variant-Lite.zip", plan, reviewed)
    published = _contents(output)
    assert "review" in generate("Full", expected=1)
    assert _contents(output) == published

    # A fresh theme changes the rendered PNGs without changing saved geometry.
    # Even a check-only run must render and compare the reviewed pixels.
    configure_palette(tmp_path / "changed-palette", custom=True)
    assert "image" in generate("Lite", "--check-only", expected=1)
    assert _contents(output) == published

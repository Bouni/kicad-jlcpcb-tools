"""Exercise ordinary export capture and cleanup through the real Generate handler."""

from collections.abc import Callable
import csv
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from tests.generation_window_support import answer_hooks
from tests.modal_test_support import review_pane
from tests.test_stock_fabrication_recovery import (
    GenerationFootprint,
    generation_window,
    mainwindow,
    make_window,
)

__all__ = ["generation_window", "mainwindow", "make_window"]


def prepare_output(context: SimpleNamespace) -> Any:
    """Keep real Store, Fabrication and controller, replacing only native plotting."""
    window = context.window
    # Decide at the real review, not at the recovery tests' deliberate stop.
    del window.review_generation_findings
    window.session.drc_findings = MagicMock(return_value=[])
    window.session.count_order_number_placeholders = MagicMock(return_value=0)
    answer_hooks(context.module, window)
    window.fabrication.generate_geber = MagicMock()
    window.fabrication.generate_excellon = MagicMock()
    window.fabrication.zip_gerber_excellon = MagicMock()
    window.library.insert_lcsc_correction_data("C100", 90, (0, 0))
    window.library.insert_lcsc_correction_data("C200", 180, (0, 0))
    return window


def read_rows(path: str) -> list[dict[str, str]]:
    """Read published CSV independently of the exporter snapshot."""
    with Path(path).open(newline="") as stream:
        return list(csv.DictReader(stream))


def test_first_export_checks_a_lone_resistor_against_the_catalog(
    generation_window: Callable[..., SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reopen after a schematic value change with the original LCSC number (#644)."""
    context = generation_window(value="100k")
    window = prepare_output(context)
    part = window.pcbnew.GetBoard().FindFootprintByReference("R1")
    assert window.store.get_part("R1")["value"] == "100k"
    assert part.field.text == "C100"
    pane = review_pane(context.module.wx.ID_CANCEL)
    monkeypatch.setattr(context.module, "GenerationReviewDialog", pane)

    window.generate_fabrication_data()

    context.message_box.assert_not_called()
    assert len(pane.instances) == 1
    (finding,) = pane.instances[0].findings
    assert finding.references == ("R1",)
    assert all(text in finding.title for text in ("C100", "10kΩ", "100kΩ"))
    assert part.field.text == "C100"
    window.fabrication.generate_geber.assert_not_called()
    assert not Path(window.fabrication.get_bom_csv_path()).exists()
    assert window.store.get_generation_count() == 0

    # A deliberate override does not edit the board or suppress the next review.
    proceed = review_pane(context.module.wx.ID_OK)
    monkeypatch.setattr(context.module, "GenerationReviewDialog", proceed)
    window.generate_fabrication_data()
    window.generate_fabrication_data()
    assert len(proceed.instances) == 2
    row = read_rows(window.fabrication.get_bom_csv_path())[0]
    assert (row["Comment"], row["LCSC"]) == ("100k", "C100")
    assert part.field.text == "C100"

    # The next export honors a replacement from KiCad, even if it is unlisted.
    part.SetField("LCSC", "C200")
    window.generate_fabrication_data()
    assert len(proceed.instances) == 2
    assert read_rows(window.fabrication.get_bom_csv_path())[0]["LCSC"] == "C200"
    assert window.store.get_generation_count() == 3
    context.message_box.assert_not_called()


def test_pre_hook_native_assignment_change_stops_export_then_retry_is_fresh(
    generation_window: Callable[[str], SimpleNamespace],
) -> None:
    """A modal/hook-time board edit cannot mix earlier CPL with later BOM mapping."""
    context = generation_window("healthy")
    window = prepare_output(context)
    footprint = window.pcbnew.GetBoard().FindFootprintByReference("R1")
    previous = dict.fromkeys(
        window.fabrication.get_artifact_paths().values(), b"previous artifact\n"
    )
    for path, content in previous.items():
        Path(path).write_bytes(content)

    def edit_during_hook(stage: str, _env: dict[str, str]) -> bool:
        """Change actual native assignment fields after placement preflight."""
        if stage == "pre":
            footprint.SetField("LCSC", "C200")
        return True

    window.run_generate_hook = edit_during_hook
    window.generate_fabrication_data()

    window.fabrication.generate_geber.assert_not_called()
    assert window.store.get_generation_count() == 0
    assert {path: Path(path).read_bytes() for path in previous} == previous
    context.message_box.assert_called_once()
    assert "changed during generation" in context.message_box.call_args.args[0]
    assert window.fabrication.output_snapshot is None
    assert not window.session.generating

    context.message_box.reset_mock()
    window.run_generate_hook = MagicMock(return_value=True)
    window.generate_fabrication_data()

    context.message_box.assert_not_called()
    assert window.store.get_generation_count() == 1
    assert read_rows(window.fabrication.get_bom_csv_path())[0]["LCSC"] == "C200"
    assert float(read_rows(window.fabrication.get_cpl_csv_path())[0]["Rotation"]) == 180
    assert window.fabrication.output_snapshot is None
    assert not window.session.generating


def drc_error(context: SimpleNamespace) -> list[Any]:
    """Return a red DRC finding, as a forced DRC with one error produces."""
    report = context.module.needs_review.__globals__["drc_findings"]
    return report(1, ["[clearance]: Clearance violation"])


@pytest.mark.parametrize("stop", ["review-cancel", "hook-cancel", "hook-error"])
def test_generation_stop_releases_snapshot_before_later_native_assignment(
    generation_window: Callable[[str], SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
) -> None:
    """Every early exit lets the next Generate operation observe new board data."""
    context = generation_window("healthy")
    window = prepare_output(context)
    if stop == "review-cancel":
        window.session.drc_findings.return_value = drc_error(context)
        pane = review_pane(context.module.wx.ID_CANCEL)
        monkeypatch.setattr(context.module, "GenerationReviewDialog", pane)
    elif stop == "hook-cancel":
        window.run_generate_hook.return_value = False
    else:
        window.run_generate_hook.side_effect = RuntimeError("hook boundary failed")

    window.generate_fabrication_data()

    assert window.store.get_generation_count() == 0
    assert window.fabrication.output_snapshot is None
    assert not window.session.generating
    window.fabrication.generate_geber.assert_not_called()
    assert not Path(window.fabrication.get_bom_csv_path()).exists()
    assert not Path(window.fabrication.get_cpl_csv_path()).exists()

    context.message_box.reset_mock()
    window.pcbnew.GetBoard().FindFootprintByReference("R1").SetField("LCSC", "C200")
    window.session.drc_findings.return_value = []
    window.run_generate_hook = MagicMock(return_value=True)
    window.generate_fabrication_data()

    context.message_box.assert_not_called()
    assert window.store.get_generation_count() == 1
    assert read_rows(window.fabrication.get_bom_csv_path())[0]["LCSC"] == "C200"
    assert float(read_rows(window.fabrication.get_cpl_csv_path())[0]["Rotation"]) == 180


def test_continue_after_a_failed_pre_hook_generates(
    generation_window: Callable[[str], SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Continue goes on to the files, though the hook that ran first failed."""
    context = generation_window("healthy")
    window = prepare_output(context)
    window.run_generate_hook.side_effect = lambda stage, _env: stage == "post"
    dialog = MagicMock()
    dialog.return_value.ShowModal.return_value = context.module.wx.ID_YES
    monkeypatch.setattr(context.module.wx, "MessageDialog", dialog)

    window.generate_fabrication_data()

    dialog.assert_called_once()
    assert "Continue generation anyway?" in dialog.call_args.args[1]
    dialog.return_value.Destroy.assert_called_once_with()
    assert window.store.get_generation_count() == 1
    assert Path(window.fabrication.get_bom_csv_path()).exists()
    context.message_box.assert_not_called()


def test_generate_anyway_writes_what_a_clean_board_writes(
    generation_window: Callable[[str], SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Going on past findings writes the same BOM and CPL bytes as no findings."""
    context = generation_window("healthy")
    window = prepare_output(context)
    window.generate_fabrication_data()
    paths = (
        window.fabrication.get_bom_csv_path(),
        window.fabrication.get_cpl_csv_path(),
    )
    clean = [Path(path).read_bytes() for path in paths]
    pane = review_pane(context.module.wx.ID_OK)
    monkeypatch.setattr(context.module, "GenerationReviewDialog", pane)
    window.session.drc_findings.return_value = drc_error(context)

    window.generate_fabrication_data()

    assert [f.title for f in pane.instances[0].findings] == [
        "DRC found 1 error violation"
    ]
    assert [Path(path).read_bytes() for path in paths] == clean
    context.message_box.assert_not_called()
    assert window.store.get_generation_count() == 2
    assert window.fabrication.output_snapshot is None
    assert not window.session.generating


def test_an_edit_asked_for_during_generation_waits_for_it(
    generation_window: Callable[[str], SimpleNamespace],
) -> None:
    """While Generate runs, the session refuses board edits; afterwards it accepts them."""
    context = generation_window("healthy")
    window = prepare_output(context)
    outcomes = []

    def clear_during_hook(stage: str, _env: dict[str, str]) -> bool:
        if stage == "pre":
            outcomes.append(window.session.clear(["R1"]))
        return True

    window.run_generate_hook = clear_during_hook
    window.generate_fabrication_data()

    assert [outcome.ok for outcome in outcomes] == [False]
    (r1,) = window.session.read_board().by_reference("R1")
    assert r1.default.fields["LCSC"].text == "C100"
    assert window.store.get_generation_count() == 1
    assert window.session.clear(["R1"]).ok


def test_a_repeated_reference_stops_as_a_problem_with_the_board(
    generation_window: Callable[..., SimpleNamespace],
) -> None:
    """Issue #986: the message lists the footprints; the log has them, and no traceback."""
    context = generation_window("healthy")
    window = prepare_output(context)
    window.logger = MagicMock()
    footprints = window.pcbnew.GetBoard().footprints
    footprints["another R1"] = GenerationFootprint(value="22k")

    window.generate_fabrication_data()

    context.message_box.assert_called_once()
    text, title, _style = context.message_box.call_args.args
    assert title == "Footprints share a reference"
    assert "R1 is on 2 footprints, which differ in value:" in text
    assert "failed during" not in text
    window.logger.exception.assert_not_called()
    (logged,) = window.logger.warning.call_args_list
    assert text in logged.args[0] % logged.args[1:]
    assert window.store.get_generation_count() == 0
    assert window.fabrication.output_snapshot is None
    assert not window.session.generating

    context.message_box.reset_mock()
    del footprints["another R1"]
    window.generate_fabrication_data()
    context.message_box.assert_not_called()
    assert window.store.get_generation_count() == 1


def test_a_long_refusal_is_shown_short_and_logged_whole(
    generation_window: Callable[..., SimpleNamespace],
) -> None:
    """The box fits the screen; the log it sends the user to has every footprint."""
    context = generation_window("healthy")
    window = prepare_output(context)
    window.logger = MagicMock()
    window.pcbnew.GetBoard().footprints.update(
        {ohms: GenerationFootprint(value=f"{ohms}R") for ohms in range(100, 160)}
    )

    window.generate_fabrication_data()

    text = context.message_box.call_args.args[0]
    assert "The log lists every footprint." in text
    assert "159R" not in text
    (logged,) = window.logger.warning.call_args_list
    assert "159R" in logged.args[0] % logged.args[1:]

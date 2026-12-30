"""Generate with controlled impedance: its checks, its reports, and doing without."""

from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any, Optional
from zipfile import ZipFile

import pytest

from .app_support import app
from .test_app_generation import (
    CHECKS,
    PLACEHOLDERS,
    _files,
    _started,
    project,
    variants,
)

__all__ = ["app", "project", "variants"]

CONFIGURATION = "Checking controlled-impedance configuration"
REVIEW = "Validating controlled-impedance review "
DISABLED = "Checking controlled impedance remains disabled "
CAPTURES = "Validating controlled-impedance captures "
REPORTS = "Generating controlled-impedance workbook and HTML report"
OMITTED = "Validating PCB identity after report omission"
REBUILT = "Rebuilding Gerber archive without impedance reports"
PLOTS = ["Plotting Gerbers", "Generating Excellon drill/map files"]
ARCHIVE = "Creating Gerber archive (.zip)"
PARTS = ["Generating placement file (CPL)", "Generating BOM"]
NAMES = ["form.xlsx", "report.html"]


class _Unreadable(RuntimeError):
    """Impedance's settings can't be read, as its storage error says."""


class _Impedance:
    """Impedance as a run of Generate asks it, for a board whose review is saved.

    ``asked`` lists the questions with their arguments. An error in
    ``failures`` is raised by the next question of that name, once.
    """

    def __init__(self, plan: Optional[str] = "plan") -> None:  # noqa: UP045
        self.plan = plan
        self.asked: list[tuple[Any, ...]] = []
        self.failures: dict[str, Exception] = {}
        self.directories: list[Path] = []

    def _ask(self, name: str, *args: Any) -> None:
        self.asked.append((name, *args))
        if name in self.failures:
            raise self.failures.pop(name)

    def preflight(self, layer_count: Any) -> Optional[str]:  # noqa: UP045
        """Return the reviewed plan, None while impedance is off."""
        self._ask("preflight", layer_count)
        return self.plan

    def verify_current(self, plan: str, layer_count: Any) -> None:
        """Note the check of the review."""
        self._ask("verify_current", plan, layer_count)

    def verify_disabled(self) -> None:
        """Note the check that impedance is still off."""
        self._ask("verify_disabled")

    def verify_omission(self) -> None:
        """Note the check of the board alone."""
        self._ask("verify_omission")

    def verify_output(self, plan: str, view: Any, layer_count: Any) -> None:
        """Note the check of the variant's view."""
        self._ask("verify_output", plan, view, layer_count)

    def render_reports(self, plan: str, view: Any, directory: Path) -> Any:
        """Write both reports."""
        self.directories.append(directory)
        self._ask("render_reports", plan, view)
        for name in NAMES:
            (directory / name).write_text(name, encoding="utf-8")
        return SimpleNamespace(
            workbook=directory / NAMES[0], html_report=directory / NAMES[1]
        )

    def verify_report_captures(self, plan: str, reports: Any, view: Any) -> None:
        """Note the check of the reports' images."""
        assert reports.workbook.name == NAMES[0]
        self._ask("verify_report_captures", plan, view)

    @property
    def names(self) -> list[str]:
        """Return what was asked, without the arguments."""
        return [name for name, *_args in self.asked]


def _open(project: SimpleNamespace, impedance: Any, variants: Any = None) -> Any:
    """Open a run with impedance, whose other checks find nothing."""
    return project.session.open_generation(
        project.fabrication,
        variants,
        impedance=impedance,
        count_placeholders=lambda: 1,
        run_drc=list,
    )


def _steps(run: Any) -> list[Callable[[], Any]]:
    """Return the steps of a run in the view's order."""
    return [
        lambda: run.begin(()),
        run.check,
        lambda: run.check_impedance(4),
        run.check_drc,
        run.run_pre_hook,
        run.resume,
        lambda: run.plot(4),
        run.archive,
        run.write_parts,
        run.publish,
    ]


def _generate(
    project: SimpleNamespace,
    impedance: Any,
    variants: Any = None,
    choose: Optional[Callable[[Any], None]] = None,  # noqa: UP045
) -> list[str]:
    """Take a run to its end; return what the ZIP holds.

    ``choose`` answers for the user when the settings can't be read, after
    which the step is taken again, as the view does.
    """
    run = _open(project, impedance, variants)
    try:
        for step in _steps(run):
            try:
                step()
            except _Unreadable:
                assert choose is not None
                choose(run)
                step()
        return _zipped(project)
    finally:
        run.end()


def _zipped(project: SimpleNamespace) -> list[str]:
    """Return which reports the published ZIP holds."""
    with ZipFile(_files(project)["gerber_zip"]) as archive:
        return [name for name in archive.namelist() if name in NAMES]


def test_a_reviewed_board_gets_its_reports(project: SimpleNamespace) -> None:
    """The review is checked again wherever the board or the settings can change."""
    impedance = _Impedance()
    assert _generate(project, impedance) == NAMES
    assert _started(project) == [
        *CHECKS[:-1],
        CONFIGURATION,
        CHECKS[-1],
        PLACEHOLDERS,
        REVIEW + "after board preparation",
        *PLOTS,
        REPORTS,
        REVIEW + "after report rendering",
        CAPTURES + "before archive",
        ARCHIVE,
        *PARTS,
        # The files are already in their final place, so nothing is checked.
        "Updating the generation count",
    ]
    assert impedance.asked == [
        ("preflight", 4),
        ("verify_current", "plan", 4),
        ("render_reports", "plan", None),
        ("verify_current", "plan", 4),
        ("verify_report_captures", "plan", None),
    ]
    assert not any(path.exists() for path in impedance.directories)


def test_a_variants_reports_come_from_the_view_its_files_do(
    project: SimpleNamespace, variants: Any
) -> None:
    """They are checked once more before they replace the last run's files."""
    impedance = _Impedance()
    assert _generate(project, impedance, variants) == NAMES
    assert _started(project)[len(CHECKS) + 2 :] == [
        REVIEW + "after board preparation",
        *PLOTS,
        "Preparing controlled-impedance output board",
        "Validating controlled-impedance output variant",
        REPORTS,
        REVIEW + "after report rendering",
        CAPTURES + "before archive",
        ARCHIVE,
        *PARTS,
        REVIEW + "before publication",
        CAPTURES + "before publication",
        "Publishing fabrication files",
    ]
    views = {args[2] for args in impedance.asked if args[0] == "verify_output"}
    (view,) = views
    assert view.variant == "A"
    assert ("verify_output", "plan", view, 4) in impedance.asked
    assert ("render_reports", "plan", view) in impedance.asked
    assert impedance.asked.count(("verify_report_captures", "plan", view)) == 2


def test_impedance_that_is_off_has_to_stay_off(
    project: SimpleNamespace, variants: Any
) -> None:
    """Without a review the ZIP has no form, so another window can't ask for one."""
    impedance = _Impedance(plan=None)
    assert _generate(project, impedance, variants) == []
    assert [name for name in _started(project) if "impedance" in name] == [
        CONFIGURATION,
        DISABLED + "after board preparation",
        DISABLED + "before Gerber archive",
        DISABLED + "before publication",
    ]
    assert impedance.names == ["preflight", *["verify_disabled"] * 3]


def test_check_impedance_says_whether_there_will_be_reports(
    project: SimpleNamespace,
) -> None:
    """The command line can insist on them."""
    for impedance, expected in ((_Impedance(), True), (_Impedance(None), False)):
        run = _open(project, impedance)
        assert run.check_impedance(None) is expected
    assert _open(project, None).check_impedance(None) is False


@pytest.mark.parametrize(
    ("question", "steps_done"),
    [("preflight", 2), ("verify_current", 5), ("verify_report_captures", 7)],
)
def test_a_step_whose_settings_cannot_be_read_can_be_taken_again(
    project: SimpleNamespace, question: str, steps_done: int
) -> None:
    """It stops before it does anything, and goes on once they can be read."""
    impedance = _Impedance()
    run = _open(project, impedance)
    steps = _steps(run)
    for step in steps[:steps_done]:
        step()
    impedance.failures[question] = _Unreadable("locked")
    with pytest.raises(_Unreadable):
        steps[steps_done]()
    assert not _files(project)["gerber_zip"].exists()
    for step in steps[steps_done:]:
        step()
    run.end()
    assert _zipped(project) == NAMES


@pytest.mark.parametrize("question", ["preflight", "verify_current"])
def test_the_user_can_do_without_the_reports(
    project: SimpleNamespace, variants: Any, question: str
) -> None:
    """The settings aren't read again, but the board is still checked."""
    impedance = _Impedance()
    impedance.failures[question] = _Unreadable("locked")
    zipped = _generate(project, impedance, variants, lambda run: run.omit_impedance())
    assert zipped == []
    asked = impedance.names
    # As the user chooses, and where the review would be checked.
    assert asked[asked.index(question) + 1 :] == ["verify_omission"] * 4
    assert impedance.directories == []
    assert _started(project)[-2:] == [OMITTED, "Publishing fabrication files"]


def test_reports_left_out_once_they_are_rendered_never_reach_the_zip(
    project: SimpleNamespace,
) -> None:
    """The settings can turn out unreadable while the reports are made."""
    impedance = _Impedance()
    run = _open(project, impedance)
    steps = _steps(run)
    for step in steps[:7]:
        step()
    assert len(impedance.directories) == 1
    run.omit_impedance()
    for step in steps[7:]:
        step()
    run.end()
    assert _zipped(project) == []


def test_reports_left_out_at_the_last_check_leave_the_zip_too(
    project: SimpleNamespace, variants: Any
) -> None:
    """The staged ZIP already has them, so it is made again before it is published."""
    impedance = _Impedance()
    run = _open(project, impedance, variants)
    *steps, publish = _steps(run)
    for step in steps:
        step()
    impedance.failures["verify_current"] = _Unreadable("locked")
    with pytest.raises(_Unreadable):
        publish()
    assert not _files(project)["gerber_zip"].exists()
    run.omit_impedance()
    publish()
    run.end()
    assert _zipped(project) == []
    assert _started(project)[-3:] == [REBUILT, OMITTED, "Publishing fabrication files"]


@pytest.mark.parametrize("stopped", [None, "render_reports", "verify_report_captures"])
def test_a_run_that_stops_leaves_no_reports_behind(
    project: SimpleNamespace,
    stopped: Optional[str],  # noqa: UP045
) -> None:
    """``end`` removes them wherever the run stopped."""
    impedance = _Impedance()
    run = _open(project, impedance)
    steps = _steps(run)
    for step in steps[:6]:
        step()
    if stopped is None:
        run.plot(4)
    else:
        impedance.failures[stopped] = ValueError("changed")
        with pytest.raises(ValueError, match="changed"):
            for step in steps[6:]:
                step()
    (directory,) = impedance.directories
    run.end()
    assert not directory.exists()
    assert not _files(project)["gerber_zip"].exists()


def _keep_reports(
    project: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """Have the removal of the next run's reports end in this error."""

    class Held(TemporaryDirectory):
        def cleanup(self) -> None:
            super().cleanup()
            raise error

    monkeypatch.setattr(project.module, "TemporaryDirectory", Held)


@pytest.mark.parametrize("error", [PermissionError, RecursionError])
def test_reports_that_cannot_be_removed_do_not_fail_a_published_run(
    project: SimpleNamespace,
    variants: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: type[Exception],
) -> None:
    """Another program can hold them open; Python 3.9 can then recurse without end."""
    run = _open(project, _Impedance(), variants)
    with monkeypatch.context() as patch:
        _keep_reports(project, patch, error("held open"))
        for step in _steps(run):
            step()
    run.end()
    assert _zipped(project) == NAMES
    (record,) = [record for record in caplog.records if record.levelname == "WARNING"]
    assert "Could not remove temporary directory" in record.getMessage()
    assert "held open" in record.getMessage()
    assert not record.exc_info


@pytest.mark.parametrize("has_variants", [False, True])
def test_no_error_from_removing_the_reports_keeps_the_next_run_from_starting(
    project: SimpleNamespace,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    has_variants: bool,
) -> None:
    """The board, the matrix and the session are let go of first."""
    matrix = request.getfixturevalue("variants") if has_variants else None
    run = _open(project, _Impedance(), matrix)
    with monkeypatch.context() as patch:
        _keep_reports(project, patch, ValueError("unforeseen"))
        for step in _steps(run)[:8]:
            step()
    with pytest.raises(ValueError, match="unforeseen"):
        run.end()
    assert not project.session.generating
    assert matrix is None or not matrix.generating
    assert _generate(project, _Impedance(), matrix) == NAMES


def test_a_refused_review_keeps_the_last_runs_files(
    project: SimpleNamespace, variants: Any
) -> None:
    """Settings saved by another window while the files were written stop the run."""
    impedance = _Impedance()
    assert _generate(project, impedance, variants) == NAMES
    before = {path: path.read_bytes() for path in _files(project).values()}
    run = _open(project, impedance, variants)
    *steps, publish = _steps(run)
    for step in steps:
        step()
    impedance.failures["verify_current"] = ValueError("settings changed")
    with pytest.raises(ValueError, match="settings changed"):
        publish()
    run.end()
    assert {path: path.read_bytes() for path in before} == before
    assert variants.cache.get_generation_count() == 1


@pytest.mark.parametrize("plan", ["plan", None])
@pytest.mark.parametrize("last", ["validate_publication", "publish_staged"])
def test_the_command_line_checks_impedance_last_too(
    project: SimpleNamespace, variants: Any, plan: Any, last: str
) -> None:
    """It ends a run without the count, or only makes sure that it could."""
    impedance = _Impedance(plan)
    run = _open(project, impedance, variants)
    for step in _steps(run)[:-1]:
        step()
    asked = len(impedance.asked)
    getattr(run, last)()
    assert impedance.names[asked:] == (
        ["verify_current", "verify_report_captures"] if plan else ["verify_disabled"]
    )
    run.end()
    assert _files(project)["gerber_zip"].exists() == (last == "publish_staged")

"""Generate through the session: its steps, the user's choices, and its files."""

from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import MagicMock
from zipfile import ZipFile

import pytest

from .app_support import app

__all__ = ["app"]

RESISTOR = {
    "category": "Resistors",
    "subcategory": "Chip Resistor - Surface Mount",
    "description": "10kΩ ±1%",
}
CHECKS = [
    "Preparing placement data",
    "Checking part consistency",
    "Checking passive part values",
    "Filling copper zones",
    "Running pre-export DRC check",
]
OUTPUT = [
    "Plotting Gerbers",
    "Generating Excellon drill/map files",
    "Creating Gerber archive (.zip)",
    "Generating placement file (CPL)",
    "Generating BOM",
]
PLACEHOLDERS = "Counting order/serial placeholders"


@pytest.fixture
def project(
    app: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[SimpleNamespace]:
    """Open a saved board with one resistor, whose files go to ``tmp_path``.

    ``hooks`` lists the hooks run, each with what it was told. ``on_hook``
    runs inside each of them, and one of the ``failing`` stages fails.
    """
    module = app.load("app.generation")
    made = SimpleNamespace(
        app=app,
        module=module,
        catalog=app.Catalog({"C100": dict(RESISTOR)}),
        drc=[],
        hooks=[],
        hook_options=[],
        failing=set(),
        on_hook=lambda stage: None,
    )
    session = app.session(
        app.fake.component(
            "R1", value="10k", footprint="Lib:R_0603", fields={"LCSC": "C100"}
        ),
        catalog=made.catalog,
        settings={"general": {}, "gerber": {}},
    )
    session.backend.board = app.fake.board_info(str(tmp_path / "board.kicad_pcb"))
    session.library = None
    session._read_board, session._held_board = session.read_board, session.held_board
    made.session = session
    made.backend = session.backend
    made.backend.order_number_placeholders = 1
    made.fabrication = app.load("fabrication").Fabrication(session, session.backend)
    made.steps = session.notices.steps

    def hook(*, stage: str, env_updates: dict[str, str], **options: Any) -> Any:
        made.hooks.append((stage, env_updates))
        made.hook_options.append((options["hooks_settings"], options["working_dir"]))
        made.on_hook(stage)
        return module.HookRunResult(succeeded=stage not in made.failing)

    monkeypatch.setattr(module, "run_configured_hook", hook)
    yield made


def _open(project: SimpleNamespace, variants: Any = None) -> Any:
    """Open a run whose DRC is the project's."""
    return project.session.open_generation(
        project.fabrication,
        variants,
        run_drc=lambda: list(project.drc),
    )


def _checked(project: SimpleNamespace, variants: Any = None) -> Any:
    """Take a run as far as what its checks found."""
    run = _open(project, variants)
    run.begin(())
    run.check()
    run.check_drc()
    return run


def _generate(project: SimpleNamespace, variants: Any = None) -> Any:
    """Take a run to its end, with nothing for the user to decide."""
    run = _checked(project, variants)
    run.run_pre_hook()
    run.resume()
    run.plot(None)
    run.archive()
    run.write_parts()
    run.publish()
    run.run_post_hook()
    run.end()
    return run


def _started(project: SimpleNamespace) -> list[str]:
    """Return the steps the view was told of, in the order they started."""
    return [text[: -len("...")] for text in project.steps if text.endswith("...")]


@pytest.mark.parametrize("record", [True, False])
def test_saved_board_stages_the_entire_bundle(
    project: SimpleNamespace, tmp_path: Path, record: bool
) -> None:
    """Hooks see the final paths while the previous release remains untouched."""
    output = tmp_path / "release"
    output.mkdir()
    session = project.session
    project.fabrication = project.app.load("fabrication").Fabrication(
        session,
        session.backend,
        directory=tmp_path / "private",
        destination=output,
        keep_plots=True,
    )
    files = _files(project)
    files["bom_csv"].write_bytes(b"previous")
    run = _checked(project)
    try:
        run.run_pre_hook()
        run.resume()
        run.plot(None)
        run.archive()
        run.write_parts()
        assert files["bom_csv"].read_bytes() == b"previous"
        assert not files["gerber_zip"].exists()
        assert project.hooks[0][1]["JLCPCB_ARTIFACT_BOM_CSV"] == str(files["bom_csv"])
        run.publish_staged(record_generation=record)
        assert session.store.get_generation_count() == int(record)
        assert all(path.is_file() for path in files.values())
        assert b"R1" in files["bom_csv"].read_bytes()
        assert list((output / "gerber").rglob("*.gbr"))
    finally:
        run.end()


def _files(project: SimpleNamespace) -> dict[str, Path]:
    """Return where each file of the current output goes."""
    paths = project.fabrication.get_artifact_paths()
    return {key: Path(path) for key, path in paths.items()}


def _finding(project: SimpleNamespace, severity: str) -> Any:
    """Return a DRC finding of this severity."""
    review = project.app.load("generation_review")
    return review.Finding(review.Severity[severity], "DRC", "Found", "Detail")


def test_a_run_writes_the_files_and_counts_itself(project: SimpleNamespace) -> None:
    """The view hears of each step as it starts and ends, and in this order."""
    project.on_hook = lambda _stage: refused.append(project.session.clear(["R1"]).ok)
    refused: list[bool] = []

    _generate(project)

    assert _started(project) == [
        *CHECKS,
        PLACEHOLDERS,
        *OUTPUT,
        "Updating the generation count",
    ]
    assert project.steps[:2] == [
        "Preparing placement data...",
        "Preparing placement data done",
    ]
    files = _files(project)
    with ZipFile(files["gerber_zip"]) as archive:
        assert {"board-CuTop.gbr", "board-PTH.drl"} <= set(archive.namelist())
    assert "C100" in files["bom_csv"].read_text()
    assert "R1" in files["cpl_csv"].read_text()
    assert project.session.store.get_generation_count() == 1
    assert refused == [False, False]
    assert project.session.clear(["R1"]).ok


def test_zones_are_only_checked_when_the_settings_say_so(
    project: SimpleNamespace,
) -> None:
    """The step's name says that nothing was refilled."""
    project.session.settings["gerber"]["fill_zones"] = False
    _checked(project).end()
    assert "Checking copper zone fills" in _started(project)
    assert "Filling copper zones" not in _started(project)


def test_findings_of_every_check_are_returned_together(
    project: SimpleNamespace,
) -> None:
    """One decision covers them all, in the order the checks ran."""
    project.session.settings["general"]["order_number"] = True
    project.backend.order_number_placeholders = 0
    project.catalog.parts["C100"]["description"] = "100kΩ ±1%"
    project.backend.zones = (
        project.app.api.EmptyZone(
            "ground", "", "GND", (project.app.api.BoardLayer("B.Cu", "B.Cu"),)
        ),
    )
    project.backend.unfillable = {"ground"}
    project.drc = [_finding(project, "ERROR")]

    run = _open(project)
    run.begin(())
    run.check()
    findings = run.check_drc()

    assert [finding.check for finding in findings] == [
        "Part values",
        "Order number",
        "Copper zones",
        "DRC",
    ]
    run.end()


@pytest.mark.parametrize("severity", ["ERROR", "WARNING"])
def test_findings_that_need_a_decision_stop_the_run_until_there_is_one(
    project: SimpleNamespace, severity: str
) -> None:
    """Without the user's choice no hook runs; with it the run goes on."""
    project.drc = [_finding(project, severity)]
    run = _checked(project)

    with pytest.raises(RuntimeError, match="Review the findings"):
        run.run_pre_hook()
    assert project.hooks == []

    assert run.run_pre_hook(generate_anyway=True).succeeded
    run.resume()
    run.end()


def test_a_note_needs_no_decision(project: SimpleNamespace) -> None:
    """An informational finding is returned and doesn't stop the run."""
    project.drc = [_finding(project, "INFO")]
    run = _checked(project)
    assert len(run.findings) == 1
    assert run.run_pre_hook().succeeded
    run.end()


def test_a_failed_pre_hook_stops_the_run_until_the_user_goes_on(
    project: SimpleNamespace,
) -> None:
    """The hook's result comes back; going on takes the user's choice."""
    project.failing.add("pre")
    run = _checked(project)
    assert not run.run_pre_hook().succeeded

    with pytest.raises(RuntimeError, match="pre-generate hook failed"):
        run.resume()
    run.resume(ignore_failed_hook=True)
    run.end()


@pytest.mark.parametrize("hook_fails", [False, True])
@pytest.mark.parametrize(
    "step",
    [
        lambda run: run.plot(None),
        lambda run: run.archive(),
        lambda run: run.write_parts(),
        lambda run: run.publish(),
        lambda run: run.validate_publication(),
        lambda run: run.publish_staged(),
        lambda run: run.run_post_hook(),
    ],
    ids=[
        "plot",
        "archive",
        "parts",
        "publish",
        "dry-run",
        "publish-staged",
        "post-hook",
    ],
)
def test_no_file_is_made_before_the_run_is_resumed(
    project: SimpleNamespace, step: Callable[[Any], None], hook_fails: bool
) -> None:
    """A caller can't pass over a failed hook, or what the hook did to the board."""
    if hook_fails:
        project.failing.add("pre")
    run = _checked(project)
    run.run_pre_hook()
    if hook_fails:
        with pytest.raises(RuntimeError, match="pre-generate hook failed"):
            run.resume()

    with pytest.raises(RuntimeError, match="has not been resumed"):
        step(run)
    run.end()

    assert not any(path.exists() for path in _files(project).values())
    assert project.backend.gerber_jobs == []
    assert project.session.store.get_generation_count() == 0


def test_a_run_refused_a_second_time_makes_no_file(
    project: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the last ``resume`` found counts, not what an earlier one did."""
    run = _checked(project)
    run.run_pre_hook()
    run.resume()
    monkeypatch.setattr(
        run._fabrication, "validate_generation", MagicMock(side_effect=RuntimeError)
    )
    with pytest.raises(RuntimeError):
        run.resume()

    with pytest.raises(RuntimeError, match="has not been resumed"):
        run.plot(None)
    run.end()
    assert project.backend.gerber_jobs == []


def test_a_failed_post_hook_keeps_the_generation(project: SimpleNamespace) -> None:
    """The files are published by then, so only the result says it failed."""
    project.failing.add("post")
    run = _checked(project)
    run.run_pre_hook()
    run.resume()
    run.plot(None)
    run.archive()
    run.write_parts()
    run.publish()
    assert not run.run_post_hook().succeeded
    run.end()
    assert project.session.store.get_generation_count() == 1


@pytest.mark.parametrize(
    "change", [{"position_nm": (5, 5)}, {"orientation_deg": 90.0}, {"side": "bottom"}]
)
def test_a_board_the_pre_hook_changed_is_not_plotted(
    project: SimpleNamespace, change: dict[str, Any]
) -> None:
    """The BOM and CPL were captured before the hook, so the run stops."""

    def edit(_stage: str) -> None:
        (part,) = project.backend.components
        project.backend.components = (replace(part, **change),)

    project.on_hook = edit
    run = _checked(project)
    run.run_pre_hook()
    with pytest.raises(RuntimeError, match="changed during generation"):
        run.resume()
    run.end()
    assert project.backend.gerber_jobs == []


def test_hooks_are_told_about_the_run(project: SimpleNamespace, tmp_path: Path) -> None:
    """The count they get is the last generation's, then this one's."""
    project.session.store.increment_generation_count()
    project.backend.order_number_placeholders = 3

    _generate(project)

    files = _files(project)
    told = {
        "JLCPCB_BOARD_PATH": str(tmp_path / "board.kicad_pcb"),
        "JLCPCB_PROJECT_DIR": str(tmp_path),
        "JLCPCB_OUTPUT_DIR": str(files["bom_csv"].parent),
        "JLCPCB_GERBER_DIR": str(tmp_path / "jlcpcb" / "gerber" / "board"),
        "JLCPCB_PLACEHOLDER_COUNT": "3",
        "JLCPCB_ARTIFACT_GERBER_ZIP": str(files["gerber_zip"]),
        "JLCPCB_ARTIFACT_BOM_CSV": str(files["bom_csv"]),
        "JLCPCB_ARTIFACT_CPL_CSV": str(files["cpl_csv"]),
    }
    assert project.hooks == [
        ("pre", {**told, "JLCPCB_HOOK_STAGE": "pre", "JLCPCB_GENERATION_COUNT": "1"}),
        ("post", {**told, "JLCPCB_HOOK_STAGE": "post", "JLCPCB_GENERATION_COUNT": "2"}),
    ]


def test_no_hook_runs_for_a_board_opened_during_the_run(
    project: SimpleNamespace, tmp_path: Path
) -> None:
    """The hook would be told of another board's file, so the run stops first."""
    run = _checked(project)
    project.backend.board = project.app.fake.board_info(
        str(tmp_path / "other.kicad_pcb"), token="other-board"
    )
    with pytest.raises(project.app.api.BoardChanged):
        run.run_pre_hook()
    run.end()
    assert project.hooks == []


def test_hooks_run_from_the_users_settings_in_the_project(
    project: SimpleNamespace, tmp_path: Path
) -> None:
    """Both hooks are the user's own, and start in the project's folder."""
    settings = {"pre_script": "check.sh", "post_script": "publish.sh"}
    project.session.settings["hooks"] = settings
    _generate(project)
    assert project.hook_options == [(settings, str(tmp_path))] * 2


def test_placeholders_are_counted_once(project: SimpleNamespace) -> None:
    """The check's count is the one the hooks get."""
    project.session.settings["general"]["order_number"] = True
    _generate(project)
    assert [step for step in _started(project) if "placeholders" in step] == [
        "Checking order/serial placeholders"
    ]
    assert {told["JLCPCB_PLACEHOLDER_COUNT"] for _stage, told in project.hooks} == {"1"}


@pytest.mark.parametrize(
    ("ready", "busy", "listed", "title"),
    [
        (True, False, True, None),
        (True, True, True, None),
        (True, False, False, "Unchecked passive values on R1"),
        (True, True, False, "The parts catalog is unavailable"),
        (False, False, False, "The parts catalog is unavailable"),
    ],
    ids=["read", "read before the update", "unlisted", "updating", "no catalog"],
)
def test_values_are_checked_against_what_the_catalog_can_tell(
    project: SimpleNamespace,
    ready: bool,
    busy: bool,
    listed: bool,
    title: Optional[str],  # noqa: UP045
) -> None:
    """A part the catalog can't be asked about is told from one it doesn't list."""
    project.catalog.ready, project.catalog.busy = ready, busy
    if not listed:
        project.catalog.parts.clear()
    run = _checked(project)
    if title is None:
        assert run.findings == []
    else:
        (finding,) = run.findings
        assert finding.title.startswith(title)
    run.end()


@pytest.mark.parametrize("error", [sqlite3.OperationalError("locked"), OSError("gone")])
def test_an_unreadable_catalog_leaves_the_value_unchecked(
    project: SimpleNamespace, caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    """The log says why; the run goes on."""
    project.catalog.failure = error
    run = _checked(project)
    (finding,) = run.findings
    assert finding.title.startswith("Unchecked passive values on R1")
    assert f"Unable to read catalog part C100: {error}" in caplog.text
    run.end()


def _assert_ready(project: SimpleNamespace) -> None:
    """Nothing was counted, and the next run goes through."""
    assert not project.session.generating
    assert project.fabrication.output_snapshot is None
    assert project.session.store.get_generation_count() == 0
    _generate(project)
    assert project.session.store.get_generation_count() == 1


def test_a_run_whose_parts_cannot_be_captured_names_the_step(
    project: SimpleNamespace,
) -> None:
    """Two footprints called R1 that disagree leave no one row to order."""
    first = project.backend.components[0]
    fake = project.app.fake
    second = fake.component("R1", uuid="second", value="22k", pads=[fake.pad()])
    project.backend.components = (first, second)
    run = _open(project)
    with pytest.raises(ValueError, match="R1"):
        run.begin(())
    assert run.steps.current == "Preparing placement data"
    run.end()
    project.backend.components = (first,)
    _assert_ready(project)


def test_a_count_that_cannot_be_saved_is_not_blamed_on_the_files(
    project: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every file is in place by then, so the error names the count."""
    locked = MagicMock(side_effect=sqlite3.OperationalError("database is locked"))
    with monkeypatch.context() as patch:
        patch.setattr(project.session.store, "increment_generation_count", locked)
        run = _checked(project)
        run.run_pre_hook()
        run.resume()
        run.plot(None)
        run.archive()
        run.write_parts()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            run.publish()
    assert run.steps.current == "Updating the generation count"
    assert all(path.exists() for path in _files(project).values())
    run.end()
    _assert_ready(project)


@pytest.mark.parametrize("with_variants", [False, True], ids=["board", "variant"])
def test_a_second_run_leaves_the_one_going_on_alone(
    project: SimpleNamespace, request: pytest.FixtureRequest, with_variants: bool
) -> None:
    """It is refused, and its ``end`` does not let go of what the first captured."""
    variants = request.getfixturevalue("variants") if with_variants else None
    run, second, unused = (_open(project, variants) for _ in range(3))
    run.begin(())
    with pytest.raises(RuntimeError, match="already running"):
        second.begin(())
    second.end()
    unused.end()
    assert project.session.generating
    assert project.fabrication.output_snapshot is not None
    assert not project.session.clear(["R1"]).ok
    assert variants is None or variants.generating
    run.end()
    assert project.session.clear(["R1"]).ok
    unused.begin(())
    run.end()
    assert project.session.generating
    unused.end()


@pytest.mark.parametrize("with_variants", [False, True], ids=["board", "variant"])
@pytest.mark.parametrize("hooked", [False, True], ids=["review", "output"])
def test_parts_that_become_unavailable_stop_the_run(
    project: SimpleNamespace,
    request: pytest.FixtureRequest,
    with_variants: bool,
    hooked: bool,
) -> None:
    """A catalog update can end badly while the user reads the findings."""
    variants = request.getfixturevalue("variants") if with_variants else None
    run = _checked(project, variants)
    store = project.session.store
    if hooked:
        run.run_pre_hook()
        run.resume()
        project.session.store = None
        with pytest.raises(RuntimeError, match="became unavailable"):
            run.publish()
    else:
        project.session.store = None
        with pytest.raises(RuntimeError, match="became unavailable"):
            run.run_pre_hook()
        assert project.hooks == []
    run.end()
    assert store.get_generation_count() == 0
    assert not any(path.exists() for path in _files(project).values())


def test_a_board_the_session_refuses_is_not_generated(
    project: SimpleNamespace,
) -> None:
    """A closed board stops the run before anything is read from it."""
    project.backend.board = None
    run = _open(project)
    with pytest.raises(project.app.api.BoardChanged):
        run.begin(())
    run.end()
    assert not project.session.generating
    assert project.backend.reads == 0


@pytest.mark.parametrize("hooked", [False, True], ids=["review", "pre-hook"])
def test_a_run_the_user_stops_lets_the_next_one_start(
    project: SimpleNamespace, hooked: bool
) -> None:
    """The view only has to call ``end``."""
    run = _checked(project)
    if hooked:
        run.run_pre_hook()
    run.end()
    _assert_ready(project)


def test_a_step_that_fails_lets_the_next_run_start(
    project: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step it failed in stays named after the error."""

    def fail(_directory: str) -> None:
        raise RuntimeError("disk full")

    run = _checked(project)
    run.run_pre_hook()
    run.resume()
    with monkeypatch.context() as patch:
        patch.setattr(project.backend, "export_drill", fail)
        with pytest.raises(RuntimeError, match="disk full"):
            run.plot(None)
    assert run.steps.current == "Generating Excellon drill/map files"
    run.end()
    _assert_ready(project)


def test_a_board_edited_after_plotting_is_not_counted(
    project: SimpleNamespace,
) -> None:
    """The files may not match the board any more, so the run stops there."""
    parts = project.backend.components
    run = _checked(project)
    run.run_pre_hook()
    run.resume()
    run.plot(None)
    run.archive()
    run.write_parts()
    project.backend.components = ()
    with pytest.raises(RuntimeError, match="changed during generation"):
        run.publish()
    run.end()
    project.backend.components = parts
    _assert_ready(project)


@pytest.fixture
def variants(project: SimpleNamespace, tmp_path: Path) -> Any:
    """Give the board variants A and B, and open its matrix with A as output."""
    api = project.app.api
    project.backend.variants = tuple(
        api.VariantDefinition(name, f"Variant {name}") for name in ("A", "B")
    )
    (tmp_path / "board.kicad_pcb").touch()
    parent = SimpleNamespace(
        settings=project.session.settings, save_settings=lambda _patch=None: None
    )
    store = project.app.load("variant.store").VariantStore(
        parent, str(tmp_path), project.backend
    )
    project.session.store = store
    session = project.session.open_variants(store)
    session.output_variant = "A"
    return session


def test_a_variants_files_are_replaced_together_at_the_end(
    project: SimpleNamespace, variants: Any
) -> None:
    """Until ``publish`` the last run's files stay; the count changes with them."""
    seen: list[tuple[str, bool, int, bool]] = []

    def look(stage: str) -> None:
        published = _files(project)["gerber_zip"].exists()
        seen.append(
            (
                stage,
                published,
                variants.cache.get_generation_count(),
                variants.generating,
            )
        )

    project.on_hook = look
    run = _checked(project, variants)
    run.run_pre_hook()
    run.resume()
    run.plot(None)
    run.archive()
    run.write_parts()
    assert not any(path.exists() for path in _files(project).values())
    run.publish()
    run.run_post_hook()
    files = _files(project)
    run.end()

    assert _started(project) == [
        *CHECKS,
        PLACEHOLDERS,
        *OUTPUT,
        "Publishing fabrication files",
    ]
    assert seen == [("pre", False, 0, True), ("post", True, 1, True)]
    assert files["gerber_zip"].name == "GERBER-board--variant-A.zip"
    assert all(path.exists() for path in files.values())
    assert [
        (told["JLCPCB_VARIANT"], told["JLCPCB_VARIANT_LABEL"])
        for _stage, told in project.hooks
    ] == [("A", "Variant A")] * 2
    assert not variants.generating
    assert project.fabrication.output_snapshot is None


def test_no_edit_is_written_while_a_variant_is_generated(
    project: SimpleNamespace, variants: Any
) -> None:
    """The session refuses its own edits too, not only the matrix's."""
    run = _checked(project, variants)
    assert not project.session.clear(["R1"]).ok
    assert project.backend.applied == []
    run.end()
    assert project.session.clear(["R1"]).ok


def test_a_cleanup_that_fails_still_accepts_edits_again(
    project: SimpleNamespace, variants: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The error is raised once the session and the matrix are let go."""

    def fail() -> None:
        raise RuntimeError("cleanup failed")

    run = _checked(project, variants)
    with monkeypatch.context() as patch:
        patch.setattr(project.fabrication, "abort_generation", fail)
        with pytest.raises(RuntimeError, match="cleanup failed"):
            run.end()
    assert not variants.generating
    assert not project.session.generating


def test_a_variant_run_refused_at_its_start_lets_go_of_the_matrix(
    project: SimpleNamespace, variants: Any
) -> None:
    """A reference the BOM can't list stops the run before it owns any files."""
    (resistor,) = project.backend.components
    project.backend.components = (replace(resistor, reference="R1,R2"),)
    run = _open(project, variants)
    with pytest.raises(ValueError, match="'R1,R2'"):
        run.begin(())
    assert run.steps.current == "Preparing placement data"
    run.end()

    assert list(Path(project.fabrication.outputdir).iterdir()) == []
    assert not variants.generating
    project.backend.components = (resistor,)
    _generate(project, variants)
    assert variants.cache.get_generation_count() == 1


def test_a_variant_run_that_stops_leaves_no_files(
    project: SimpleNamespace, variants: Any
) -> None:
    """``end`` removes what was written, and the matrix accepts edits again."""
    run = _checked(project, variants)
    run.run_pre_hook()
    run.resume()
    run.plot(None)
    run.end()

    output = Path(project.fabrication.outputdir)
    assert list(output.iterdir()) == []
    assert not variants.generating
    assert variants.cache.get_generation_count() == 0
    _generate(project, variants)
    assert variants.cache.get_generation_count() == 1


def test_another_windows_generation_stops_a_variants_publication(
    project: SimpleNamespace, variants: Any
) -> None:
    """The count this run read is no longer the last one, so its files stay out."""
    run = _checked(project, variants)
    run.run_pre_hook()
    run.resume()
    run.plot(None)
    run.archive()
    run.write_parts()
    variants.cache.increment_generation_count()
    with pytest.raises(Exception, match="generation count changed from 0 to 1"):
        run.publish()
    assert run.steps.current == "Publishing fabrication files"
    run.end()
    assert list(Path(project.fabrication.outputdir).iterdir()) == []

"""Drive command-line generation through the real publication and review paths."""

from argparse import Namespace
from collections.abc import Iterator
from contextlib import closing, nullcontext
import csv
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

from tests.test_app_generation_impedance import NAMES, _Impedance
from tests.test_legacy_part_migration import legacy_row, seed
from tests.test_stock_download_lifecycle import seed_catalog
from tests.wx_harness import load_siblings, module, wx_stubs


@pytest.fixture
def project(tmp_path: Path) -> Iterator[SimpleNamespace]:
    """Provide a board with an assigned part and no order-number placeholder."""
    source = tmp_path / "project"
    source.mkdir()
    board = source / "board.kicad_pcb"
    board.write_bytes(b"saved")
    output = tmp_path / "release"

    def open_board(path: Path) -> nullcontext:
        assert Path(path) == board
        return nullcontext(backend)

    plugin = module("_cli_generation.plugin", open_board=open_board)
    with load_siblings(
        "_cli_generation",
        (
            "kicad_backend.fake",
            "store",
            "cli",
            "core.file_lock",
            "parts_catalog",
            "cli_generation",
        ),
        {plugin.__name__: plugin, **wx_stubs()},
    ) as modules:
        fake = modules["kicad_backend.fake"]
        backend = fake.FakeBackend(
            [fake.component("R1", value="10k", fields={"LCSC": "C123"})],
            info=fake.board_info(str(board)),
        )

        def generate(*options: str) -> int:
            """Parse the flags again, as a new invocation would."""
            return modules["cli"].main(
                [
                    "generate",
                    str(board),
                    "--output-dir",
                    str(output),
                    "--no-drc",
                    "--no-corrections",
                    *options,
                ]
            )

        yield SimpleNamespace(
            generate=generate,
            board=board,
            output=output,
            backend=backend,
            fake=fake,
            store=modules["store"].Store(None, str(source)),
            file_lock=modules["core.file_lock"].file_lock,
            catalog=modules["parts_catalog"],
            generation=modules["cli_generation"],
        )


def test_legacy_numbers_require_review_on_every_run(
    project: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """The old database is evidence, never an automatic source of BOM values."""
    backend = project.backend
    backend.order_number_placeholders = 1
    # Without pads or a part number it would be artwork, which the BOM leaves out.
    pads = [project.fake.pad(), project.fake.pad()]
    backend.components = (project.fake.component("R1", value="10k", pads=pads),)
    db = Path(project.store.dbfile)
    db.parent.mkdir()
    seed(db, (legacy_row(footprint="Footprint"),))
    saved = db.read_bytes()
    project.output.mkdir()
    bom = project.output / "BOM-board.csv"
    bom.write_bytes(b"previous")
    assert project.generate() == 1
    assert (
        "R1" in caplog.text
        and "C123" in caplog.text
        and "legacy" in caplog.text.lower()
    )
    assert not backend.gerber_jobs
    assert project.generate("--check-only", "--no-lcsc-bom-cpl") == 1
    assert bom.read_bytes() == b"previous"
    assert project.generate("--allow-warnings") == 0
    assert b"R1" in bom.read_bytes() and b"C123" not in bom.read_bytes()
    assert project.generate() == 1
    assert db.read_bytes() == saved and not backend.applied
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("ALTER TABLE part_info RENAME TO part_info_archive")
    assert project.generate() == 0


def test_legacy_warning_only_covers_missing_populated_bom_parts(
    project: SimpleNamespace,
) -> None:
    """Respect saved assignments and clears, stale matches, exclusions and DNP."""
    backend = project.backend
    backend.order_number_placeholders = 1
    make = project.fake.component
    backend.components = (
        make("R1", value="10k", fields={"LCSC": "C987"}),
        make("R2", value="10k", fields={"LCSC": ""}),
        make("R3", value="20k"),
        make("R4", value="10k", dnp=True),
        make("R5", value="10k", exclude_from_bom=True),
        make("R6", value="10k"),
        make("H1", fields=[("Notes", "first"), ("Notes", "second")], dnp=True),
    )
    db = Path(project.store.dbfile)
    db.parent.mkdir()
    seed(
        db,
        tuple(
            legacy_row(
                reference=f"R{i}",
                footprint="Footprint",
                exclude_from_bom=int(i == 5),
                lcsc="invalid" if i == 6 else "C123",
            )
            for i in range(1, 7)
        ),
    )
    assert project.generate() == 0
    assert b"C987" in (project.output / "BOM-board.csv").read_bytes()


def test_legacy_assignment_appearing_after_review_blocks_publication(
    project: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Do not publish a blank BOM if a legacy editor adds a match after review."""
    project.backend.order_number_placeholders = 1
    project.backend.components = (project.fake.component("R1", value="10k"),)
    db = Path(project.store.dbfile)
    db.parent.mkdir()
    fabrication = project.generation.Fabrication
    generate_bom = fabrication.generate_bom

    def generate_and_edit(self: Any) -> None:
        generate_bom(self)
        seed(db, (legacy_row(footprint="Footprint"),))

    monkeypatch.setattr(fabrication, "generate_bom", generate_and_edit)
    assert project.generate() == 1
    assert "Legacy assignments changed" in capsys.readouterr().err
    assert not (project.output / "BOM-board.csv").exists()


def test_legacy_warning_follows_published_variant(project: SimpleNamespace) -> None:
    """An unassigned Default does not override an explicit variant number."""
    backend = project.backend
    backend.order_number_placeholders = 1
    component = project.fake.component("R1", value="10k")
    backend.components = (component,)
    backend.variants = (project.fake.VariantDefinition("Lite", "Lite"),)
    db = Path(project.store.dbfile)
    db.parent.mkdir()
    seed(db, (legacy_row(footprint="Footprint"),))
    assert project.generate("--variant", "Lite") == 1
    backend.records[component.uuid, "Lite"] = project.fake.VariantRecord(
        fields={"LCSC": "C987"}
    )
    assert project.generate("--variant", "Lite") == 0
    assert b"C987" in (project.output / "BOM-board--variant-Lite.csv").read_bytes()
    assert project.generate() == 1


def test_default_variant_respects_a_real_name(project: SimpleNamespace) -> None:
    """Only select the base by its label if no native variant has that name."""
    project.backend.order_number_placeholders = 1
    assert project.generate("--variant", "Default") == 0
    assert (project.output / "BOM-board.csv").exists()
    project.backend.variants = (project.fake.VariantDefinition("Lite", "Lite"),)
    assert project.generate("--variant", "Default") == 0
    named = project.output / "BOM-board--variant-Default.csv"
    assert not named.exists()
    project.backend.variants = (project.fake.VariantDefinition("Default", "Default"),)
    assert project.generate("--variant", "Default") == 0
    assert named.exists()


@pytest.mark.parametrize("variants", [False, True])
def test_footprint_check_setting_leaves_the_correction_rules(
    project: SimpleNamespace,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    variants: bool,
) -> None:
    """The editor's settings file works here, and the log says what has no effect."""
    caplog.set_level("INFO")
    project.backend.order_number_placeholders = 1
    if variants:
        project.backend.variants = (project.fake.VariantDefinition("Lite", "Lite"),)
    db = Path(project.store.dbfile)
    db.parent.mkdir()
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("CREATE TABLE correction (regex, rotation, offset_x, offset_y)")
        con.execute("INSERT INTO correction VALUES ('Footprint', 90, 0, 0)")
    saved = db.read_bytes()
    cpl = project.output / "CPL-board.csv"
    note = "The command line does not use JLC's footprints"
    assert project.generate() == 0
    without = cpl.read_bytes()
    (row,) = csv.DictReader(cpl.read_text("utf-8-sig").splitlines())
    assert (row["Designator"], float(row["Rotation"])) == ("R1", 90)
    assert note not in caplog.text
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps({"jlcfootprint": {"enabled": True, "exact_origin": True}}),
        encoding="utf-8",
    )
    assert project.generate("--settings", str(settings)) == 0
    assert cpl.read_bytes() == without
    assert caplog.text.count("Use JLC footprint data for rotations") == 1
    assert note in caplog.text
    assert db.read_bytes() == saved and list(db.parent.iterdir()) == [db]
    assert sorted(project.board.parent.iterdir()) == sorted([project.board, db.parent])


@pytest.mark.parametrize("check_only", [False, True])
def test_a_saved_impedance_review_is_part_of_the_run(
    project: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, check_only: bool
) -> None:
    """The ZIP gets its reports, and it is checked last before anything is published."""
    project.backend.order_number_placeholders = 1
    impedance = _Impedance()
    impedance.close = lambda: None
    monkeypatch.setattr(
        project.generation.ImpedanceExport, "for_project", lambda *_args: impedance
    )
    options = ("--check-only",) if check_only else ()
    assert project.generate("--require-impedance", *options) == 0
    checks = ["verify_current", "verify_report_captures"]
    assert impedance.names == [
        "preflight",
        "verify_current",
        "render_reports",
        *checks,  # before the ZIP
        *checks,  # before publication
    ]
    zipped = [
        name
        for path in project.output.glob("*.zip")
        for name in ZipFile(path).namelist()
        if name in NAMES
    ]
    assert zipped == ([] if check_only else NAMES)


def test_cli_store_reads_and_holds_the_same_saved_board(
    project: SimpleNamespace,
) -> None:
    """Ordinary store lookups must use the session's checked board snapshots."""
    cli = project.generation
    catalog = cli._Catalog(None)
    session = cli.PluginSession(project.backend, cli._Console(), catalog)
    cli._open_project(session, Namespace(board=project.board, variant=""))
    assert session.store.read_all()[0]["lcsc"] == "C123"
    reads = project.backend.reads
    assert session.store.get_part("R1")["value"] == "10k"
    assert project.backend.reads == reads
    with pytest.raises(RuntimeError, match="read-only"):
        catalog.forget_part_preferences([("Footprint", "10k", "C123")])


@pytest.mark.parametrize("options", [(), ("--record-generation",)])
def test_concurrent_publication_keeps_previous_release(
    project: SimpleNamespace,
    options: tuple[str, ...],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Do not interleave two sets of files, even when counting is disabled."""
    project.output.mkdir()
    bom = project.output / "BOM-board.csv"
    bom.write_bytes(b"previous")
    with project.file_lock(project.output / ".jlcpcb-generation.lock"):
        assert project.generate("--allow-warnings", *options) == 1
    assert "publishing" in capsys.readouterr().err
    assert bom.read_bytes() == b"previous"
    assert not list(project.output.glob("*.zip"))
    assert list(project.board.parent.iterdir()) == [project.board]
    assert project.generate("--allow-warnings", *options) == 0


def test_catalog_read_error_stops_publication(
    project: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failed lookup after initial validation is not a missing catalog entry."""
    catalog = tmp_path / "parts.db"
    seed_catalog(catalog, lcsc="C123")

    def fail_read(con: sqlite3.Connection, part: Any) -> dict[str, Any]:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(project.catalog, "part_details", fail_read)
    assert (
        project.generate(
            "--catalog", str(catalog), "--allow-warnings", "--bom-manufacturer-columns"
        )
        == 1
    )
    assert "disk I/O error" in capsys.readouterr().err
    assert not list(project.output.iterdir())


def test_review_blocks_until_warnings_are_allowed(
    project: SimpleNamespace, tmp_path: Path
) -> None:
    """After review, optional raw plots match the ZIP and failed runs keep it."""
    assert project.generate() != 0
    assert not project.backend.gerber_jobs
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps(
            {"gerber": {"plot_values": False}, "hooks": {"pre_script": "missing"}}
        ),
        encoding="utf-8",
    )
    assert (
        project.generate(
            "--settings", str(settings), "--allow-warnings", "--keep-plots"
        )
        == 0
    )
    assert not project.backend.gerber_jobs[-1].plot_values
    output = project.output
    assert "C123" in (output / "BOM-board.csv").read_text("utf-8")
    assert "R1" in (output / "CPL-board.csv").read_text("utf-8")
    with ZipFile(output / "GERBER-board.zip") as archive:
        plots = {
            p.name: p.read_bytes()
            for p in (output / "gerber").rglob("*")
            if p.is_file()
        }
        assert {"board-CuTop.gbr", "board-PTH.drl"} <= plots.keys()
        assert plots == {name: archive.read(name) for name in archive.namelist()}
    previous = {p: p.read_bytes() for p in output.iterdir() if p.is_file()}
    assert project.generate("--allow-warnings", "--require-impedance") != 0
    assert all(path.read_bytes() == data for path, data in previous.items())
    assert list(project.board.parent.iterdir()) == [project.board]


@pytest.mark.parametrize("failure", ["none", "pre", "rewrite", "sheet", "post"])
def test_hooks_and_counter_follow_publication(
    project: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    """Only publication advances the count, even when the post-hook fails."""
    hook = tmp_path / "hook.py"
    hook.write_text(
        "from os import environ\n"
        "from pathlib import Path\n"
        "stage = environ['JLCPCB_HOOK_STAGE']\n"
        "with Path('events').open('a') as events:\n"
        "    events.write(stage + environ['JLCPCB_GENERATION_COUNT'] + '\\n')\n"
        f"if {failure!r} == 'rewrite' and stage == 'pre':\n"
        "    Path(environ['JLCPCB_BOARD_PATH']).write_bytes(b'changed')\n"
        f"if {failure!r} == 'sheet' and stage == 'pre':\n"
        "    Path('child.kicad_sch').write_text('(kicad_sch (version 20240101))')\n"
        f"if stage == {failure!r}: raise SystemExit(9)\n",
        encoding="utf-8",
    )
    run = subprocess.run

    def run_python(
        command: list[str], **options: Any
    ) -> subprocess.CompletedProcess[str]:
        """Launch the script with this Python on every platform."""
        return run([sys.executable, *command], **options)

    monkeypatch.setattr(subprocess, "run", run_python)
    monkeypatch.chdir(tmp_path)
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps({"hooks": {"pre_script": hook.name, "post_script": hook.name}}),
        encoding="utf-8",
    )
    options = (
        "--allow-warnings",
        "--settings",
        str(settings),
        "--run-hooks",
        "--record-generation",
    )
    if failure == "sheet":
        root = project.board.with_suffix(".kicad_sch")
        root.write_text('(kicad_sch (sheet (property "Sheetfile" "child.kicad_sch")))')
        root.with_name("child.kicad_sch").write_text("(kicad_sch)")
        monkeypatch.setattr(project.generation, "run_checks", Mock(return_value=[]))
        options += ("--erc",)
    if failure == "none":
        assert project.generate(*options, "--check-only") == 0
        assert project.backend.gerber_jobs
        assert list(project.board.parent.iterdir()) == [project.board]
        assert not list(project.output.rglob("*"))

    project.output.mkdir(exist_ok=True)
    bom = project.output / "BOM-board.csv"
    bom.write_bytes(b"previous")
    result = project.generate(*options)
    assert (result == 0) == (failure == "none")
    events = (project.board.parent / "events").read_text().splitlines()
    if failure in ("pre", "rewrite", "sheet"):
        assert events == ["pre0"]
        assert project.store.get_generation_count() == 0
        assert bom.read_bytes() == b"previous"
        assert not list(project.output.glob("*.zip"))
        if failure == "rewrite":
            assert project.board.read_bytes() == b"changed"
    else:
        assert events == ["pre0", "post1"]
        assert project.store.get_generation_count() == 1
        assert "C123" in bom.read_text("utf-8")
        assert (project.output / "GERBER-board.zip").is_file()
        assert not (project.output / "gerber").exists()

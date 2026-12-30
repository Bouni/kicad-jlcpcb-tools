"""Exercise the installed-style CLI in fresh processes on real KiCad boards."""

from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from tests.native_kicad_support import native_bindings, requires_native_plotting
from tests.test_golden_outputs import (
    ROOT,
    _copy_board,
    _corrections,
    check_golden,
    golden_modules,
    published_files,
)
from tests.test_kicad_user_paths_native import (
    FIXTURES,
    _point,
    _violating_copy,
    build_board,
)
from tests.test_legacy_part_migration import legacy_row, seed

__all__ = ["golden_modules", "native_bindings"]
pytestmark = [pytest.mark.native_kicad, requires_native_plotting]


def _generate(
    board: Path, output: Path, *options: str, timeout: int = 120
) -> subprocess.CompletedProcess[str]:
    """Run outside the plugin folder with no interactive input available."""
    return subprocess.run(
        [
            sys.executable,
            str(ROOT / "cli.py"),
            "generate",
            str(board),
            "--output-dir",
            str(output),
            *options,
        ],
        cwd=board.parent,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=timeout,
        check=False,
    )


def _contents(directory: Path) -> dict[Path, bytes]:
    """Include project metadata and raw output bytes in mutation checks."""
    return {
        path.relative_to(directory): path.read_bytes()
        for path in directory.rglob("*")
        if path.is_file()
    }


@pytest.mark.kicad_golden
@pytest.mark.parametrize(
    ("name", "variants"),
    [
        ("two_layer", ("",)),
        ("four_layer", ("",)),
        pytest.param(
            "variants", ("", "Lite", "Full"), marks=pytest.mark.kicad_variants
        ),
    ],
)
def test_cli_matches_saved_fabrication_outputs(
    golden_modules: SimpleNamespace,
    tmp_path: Path,
    name: str,
    variants: tuple[str, ...],
) -> None:
    """Check every plot, drill, map and assembly CSV with project corrections."""
    board = _copy_board(name, tmp_path, golden_modules.pcbnew)
    database = board.parent / "jlcpcb" / "project.db"
    database.parent.mkdir()
    rules = _corrections(golden_modules.correction_data)
    with closing(sqlite3.connect(database)) as con, con:
        con.execute("CREATE TABLE correction (regex, rotation, offset_x, offset_y)")
        con.execute("CREATE TABLE lcsc_correction (lcsc, rotation, offset_x, offset_y)")
        for rule in rules:
            if isinstance(rule, golden_modules.correction_data.LcscCorrection):
                con.execute(
                    "INSERT INTO lcsc_correction VALUES (?, ?, ?, ?)", rule.db_row()
                )
            else:
                con.execute("INSERT INTO correction VALUES (?, ?, ?, ?)", rule.db_row())

    saved = _contents(board.parent)
    output = tmp_path / "release files"
    for variant in variants:
        selection = ("--variant", variant) if variant else ()
        result = _generate(board, output, "--allow-warnings", "--no-drc", *selection)
        assert result.returncode == 0, result.stdout
        assert _contents(board.parent) == saved
    check_golden(name, golden_modules.pcbnew, published_files(output), update="")


def test_cli_publishes_clean_board_with_default_checks(
    native_bindings: SimpleNamespace, tmp_path: Path
) -> None:
    """Run the release command without waiving any review findings."""
    project = tmp_path / "project"
    project.mkdir()
    pcbnew = native_bindings.pcbnew
    path = build_board(pcbnew, project)
    board = pcbnew.LoadBoard(str(path))
    marker = pcbnew.PCB_TEXT(board)
    marker.SetText("JLCJLCJLCJLC")
    marker.SetLayer(pcbnew.F_SilkS)
    marker.SetPosition(_point(pcbnew, 20, 14))
    board.Add(marker)
    assert pcbnew.SaveBoard(str(path), board)
    major = str(pcbnew.GetMajorMinorVersion()).partition(".")[0]
    project_file = path.with_suffix(".kicad_pro")
    shutil.copyfile(FIXTURES / f"kicad{major}" / project_file.name, project_file)
    saved = _contents(project)
    output = tmp_path / "release"
    options = ["--no-corrections"]
    if major == "7":
        options.append("--no-drc")
    result = _generate(path, output, *options)
    assert result.returncode == 0, result.stdout
    assert _contents(project) == saved
    files = published_files(output)
    assert b"C25804" in files["BOM-user_paths.csv"]
    assert b"R1" in files["CPL-user_paths.csv"]
    assert any(name.endswith(".gbr") for name in files)
    assert any(name.endswith(".drl") for name in files)

    # D1 has no LCSC field. Reopening this board with historical assignments
    # must stop the release before the previous files or legacy data change.
    database = project / "jlcpcb" / "project.db"
    database.parent.mkdir()
    seed(
        database,
        (legacy_row(reference="D1", value="LED", footprint="LED_0603_1608Metric"),),
    )
    saved = _contents(project)
    published = _contents(output)
    blocked = _generate(
        path, output, "--no-corrections", "--no-drc", "--variant", "Default"
    )
    assert blocked.returncode == 1, blocked.stdout
    assert "D1 (C123)" in blocked.stdout and "--allow-warnings" in blocked.stdout
    assert _contents(project) == saved
    assert _contents(output) == published


def test_cli_rule_checks_refuse_violations_without_replacing_outputs(
    native_bindings: SimpleNamespace, tmp_path: Path
) -> None:
    """Report both unconnected pins and a clearance error despite --allow-warnings."""
    project = tmp_path / "project"
    project.mkdir()
    pcbnew = native_bindings.pcbnew
    board = _violating_copy(pcbnew, build_board(pcbnew, project))
    major = str(pcbnew.GetMajorMinorVersion()).partition(".")[0]
    options = ["--no-corrections", "--drc", "--allow-warnings"]
    if major != "7":
        fixture = FIXTURES / f"kicad{major}"
        for name in ("user_paths.kicad_sch", "user_paths.kicad_pro"):
            shutil.copyfile(fixture / name, project / name)
        options.extend(["--erc", "--schematic", str(project / "user_paths.kicad_sch")])
    saved = _contents(project)
    output = tmp_path / "release"
    output.mkdir()
    for name in ("BOM-violating.csv", "CPL-violating.csv", "GERBER-violating.zip"):
        (output / name).write_bytes(b"previous release")
    before = _contents(output)

    result = _generate(board, output, *options)
    assert result.returncode == 1, result.stdout
    if major == "7":
        assert "requires KiCad 8 or newer" in result.stdout, result.stdout
    else:
        assert "ERC found error violations" in result.stdout, result.stdout
        assert "DRC found error violations" in result.stdout, result.stdout
    assert _contents(project) == saved
    assert _contents(output) == before

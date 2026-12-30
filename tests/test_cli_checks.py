"""Exercise the CLI rule check boundary without a KiCad installation."""

from collections.abc import Iterator
import json
from pathlib import Path
from string import Template
import subprocess
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from .wx_harness import load_siblings


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch) -> Iterator[ModuleType]:
    """Use a private plugin package and a stable executable path."""
    monkeypatch.setenv("KICAD_CLI", "KiCad Suite/kicad-cli")
    with load_siblings("_cli_checks_tests", ("cli_checks",), {}) as modules:
        yield modules["cli_checks"]


def _backend(version: str = "10.0") -> SimpleNamespace:
    """Save different copper from the last saved PCB."""

    def save(path: Path) -> None:
        path.write_bytes(b"refilled")

    return SimpleNamespace(
        capabilities=SimpleNamespace(kicad_version=version), save_prepared_board=save
    )


def test_erc_keeps_the_selected_root_and_includes_other_project_sheets(
    checks: ModuleType, tmp_path: Path
) -> None:
    """KiCad 10 checks all roots when the requested one belongs to the project."""
    root = tmp_path / "main.kicad_sch"
    power = tmp_path / "power.kicad_sch"
    for sheet in (root, power):
        sheet.write_text("(kicad_sch)")
    listed = [{"filename": power.name}, {"filename": root.name}]
    root.with_suffix(".kicad_pro").write_text(
        json.dumps({"schematic": {"top_level_sheets": listed}})
    )
    inputs = checks.erc_inputs(root)
    assert inputs[0] == root
    assert power in inputs
    private = checks._private_schematic(inputs, tmp_path / "scratch")
    assert private.with_name(power.name).read_bytes() == power.read_bytes()


def test_checks_use_private_schematic_hierarchy_and_prepared_copper(
    checks: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the privately saved board and reports may change during checking."""
    pcb = tmp_path / "project with spaces" / "my board.kicad_pcb"
    pcb.parent.mkdir()
    sources = {
        pcb: b"old fills",
        pcb.with_suffix(".kicad_pro"): b"project",
        pcb.with_suffix(".kicad_dru"): b"rules",
        pcb.with_suffix(
            ".kicad_sch"
        ): b'(kicad_sch (sheet (property "Sheetfile" "../child.kicad_sch")))',
        tmp_path / "child.kicad_sch": b"(kicad_sch)",
        pcb.parent / "sym-lib-table": (
            b'(sym_lib_table (lib (uri "${KIPRJMOD}/symbols.kicad_sym")))'
        ),
        pcb.parent / "fp-lib-table": (
            b'(fp_lib_table (lib (uri "${KIPRJMOD}/parts.pretty"))'
            b' (lib (uri "${OTHER}/global.pretty")))'
        ),
    }
    for path, data in sources.items():
        path.write_bytes(data)
    reports = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        assert command[0] == "KiCad Suite/kicad-cli"
        assert kwargs["timeout"] > 0 and kwargs["stdin"] == subprocess.DEVNULL
        if command[1:] == ["version"]:
            return subprocess.CompletedProcess(command, 0, "10.0.7\n", "")
        assert command[3:6] == [
            "--severity-error",
            "--exit-code-violations",
            "--output",
        ]
        report, source = map(Path, command[6:])
        assert report.parent != tmp_path
        reports.append(report)
        table = "sym-lib-table" if command[1] == "sch" else "fp-lib-table"
        staged = source.parent / table
        assert staged.is_file() and not staged.is_symlink()
        # KiCad sets KIPRJMOD to the folder of the file it actually opens.
        env = {**kwargs["env"], "KIPRJMOD": source.parent.as_posix()}
        assert Template(staged.read_text(encoding="utf-8")).safe_substitute(env) == (
            Template(sources[pcb.parent / table].decode()).safe_substitute(
                {**env, "KIPRJMOD": pcb.parent.as_posix()}
            )
        )
        if command[1:3] == ["sch", "erc"]:
            assert source != pcb.with_suffix(".kicad_sch")
            assert source.read_bytes() == sources[pcb.with_suffix(".kicad_sch")]
            assert (source.parent / "../child.kicad_sch").read_bytes() == b"(kicad_sch)"
            assert source.with_suffix(".kicad_pro").read_bytes() == b"project"
            source.with_suffix(".kicad_prl").write_bytes(b"KiCad local state")
            report.write_text("unconnected pin", encoding="utf-8")
            return subprocess.CompletedProcess(command, 5, "", "")
        assert command[1:3] == ["pcb", "drc"]
        assert source.parent == report.parent and source.name == pcb.name
        assert source.read_bytes() == b"refilled"
        assert source.with_suffix(".kicad_pro").read_bytes() == b"project"
        assert source.with_suffix(".kicad_dru").read_bytes() == b"rules"
        report.write_text("no violations", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(checks.subprocess, "run", run)
    findings = checks.run_checks(
        _backend(), pcb, checks.erc_inputs(pcb.with_suffix(".kicad_sch")), drc=True
    )
    assert [(f.check, f.severity, f.detail) for f in findings] == [
        ("ERC", checks.Severity.ERROR, "unconnected pin")
    ]
    assert len(reports) == 2
    assert all(not path.exists() for path in reports)
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == sources


@pytest.mark.parametrize(
    "version, responses, expected",
    [
        ("7.0", [], "requires KiCad 8"),
        ("8.0", [FileNotFoundError("no executable")], "no executable"),
        (
            "9.0",
            [subprocess.CompletedProcess([], 0, "10.0.7", "")],
            "Expected kicad-cli 9",
        ),
        (
            "10.0",
            [subprocess.CompletedProcess([], 1, "", "bad version")],
            "bad version",
        ),
    ],
)
def test_missing_or_incompatible_cli(
    checks: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    responses: list[Any],
    expected: str,
) -> None:
    """A requested check must run on the matching KiCad major."""
    run = Mock(side_effect=responses)
    monkeypatch.setattr(checks.subprocess, "run", run)
    backend = _backend(version)
    path = tmp_path / "test.kicad_pcb"
    assert checks.run_checks(backend, path, (), drc=False) == []
    run.assert_not_called()
    (finding,) = checks.run_checks(backend, path, (), drc=True)
    assert finding.severity == checks.Severity.ERROR
    assert expected in finding.title


def test_missing_cli_on_path_explains_the_override(
    checks: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Help users with a KiCad bundle outside PATH select its executable."""
    monkeypatch.delenv("KICAD_CLI")
    monkeypatch.setenv("PATH", str(tmp_path))
    (finding,) = checks.run_checks(
        _backend(), tmp_path / "board.kicad_pcb", (), drc=True
    )
    assert finding.severity == checks.Severity.ERROR
    assert "KICAD_CLI" in finding.title and "kicad-cli" in finding.title


@pytest.mark.parametrize(
    "result, expected",
    [
        (subprocess.TimeoutExpired("kicad-cli", 300), "timed out"),
        (subprocess.CompletedProcess([], 1, "", "bad PCB"), "bad PCB"),
        (subprocess.CompletedProcess([], 0, "", ""), "no DRC report"),
    ],
)
def test_failed_drc_is_an_error(
    checks: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    result: Any,
    expected: str,
) -> None:
    """A failed invocation or missing report must never pass as a clean PCB."""
    version = subprocess.CompletedProcess([], 0, "8.0.4", "")
    monkeypatch.setattr(checks.subprocess, "run", Mock(side_effect=[version, result]))
    (finding,) = checks.run_checks(
        _backend("8.0"), tmp_path / "test.kicad_pcb", (), drc=True
    )
    assert finding.check == "DRC" and finding.severity == checks.Severity.ERROR
    assert expected in finding.title

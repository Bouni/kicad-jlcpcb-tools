"""Test direct startup, CLI settings and exit codes separately from native plotting."""

from collections.abc import Iterator
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from .wx_harness import ROOT, load_siblings, module


@pytest.fixture
def cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """Keep argument handling real and stop at the generation or download boundary."""
    monkeypatch.chdir(tmp_path)
    pcb = tmp_path / "board.kicad_pcb"
    pcb.touch()
    generate = Mock()
    download = Mock(return_value=tmp_path / "parts.db")
    stubs = {
        "_cli_tests.cli_generation": module(
            "_cli_tests.cli_generation", generate_board=generate
        ),
        "_cli_tests.parts_catalog": module(
            "_cli_tests.parts_catalog", download_catalog=download
        ),
    }
    with load_siblings("_cli_tests", ("cli",), stubs) as modules:
        yield SimpleNamespace(
            main=modules["cli"].main, pcb=pcb, generate=generate, download=download
        )


@pytest.mark.parametrize("command", [["generate"], ["database", "download"]])
def test_script_help_without_site_packages(tmp_path: Path, command: list[str]) -> None:
    """Direct invocation must not require wx, pcbnew, requests or the plugin loader."""
    result = subprocess.run(
        [sys.executable, "-I", "-S", str(ROOT / "cli.py"), *command, "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "--output-dir" in result.stdout
    assert "--verbose" in result.stdout
    assert not list(tmp_path.iterdir())


def test_generation_overrides(cli: SimpleNamespace, tmp_path: Path) -> None:
    """Shipped defaults, explicit settings and flags apply in that order."""
    config = tmp_path / "build.json"
    source = '{"gerber":{"plot_values":false,"plot_references":false,"fill_zones":false},"general":{"order_number":false}}'
    config.write_text(source, encoding="utf-8")
    assert (
        cli.main(
            [
                "generate",
                cli.pcb.name,
                "--output-dir",
                "artifacts",
                "--settings",
                config.name,
                "--plot-values",
                "--no-lcsc-bom-cpl",
                "--variant",
                "Lite",
                "--layers",
                "4",
                "--schematic",
                "root.kicad_sch",
                "--require-impedance",
                "--global-db",
                "global.db",
            ]
        )
        == 0
    )
    args, settings = cli.generate.call_args.args
    assert args.board == cli.pcb and args.output_dir == tmp_path / "artifacts"
    assert args.schematic == tmp_path / "root.kicad_sch"
    assert args.global_db == tmp_path / "global.db"
    assert args.variant == "Lite" and args.layers == 4 and args.require_impedance
    assert settings["general"]["order_number"] is False
    assert settings["gerber"]["plot_values"] is True
    assert settings["gerber"]["plot_references"] is False
    assert settings["gerber"]["lcsc_bom_cpl"] is False
    assert settings["gerber"]["force_drc"] and settings["gerber"]["fill_zones"]
    assert config.read_text(encoding="utf-8") == source
    cli.download.assert_not_called()


def test_check_only(cli: SimpleNamespace) -> None:
    """A dry run requests no writes even when given flags for normal generation."""
    assert (
        cli.main(
            [
                "generate",
                cli.pcb.name,
                "--check-only",
                "--no-corrections",
                "--erc",
                "--no-drc",
                "--no-fill-zones",
                "--run-hooks",
                "--keep-plots",
                "--record-generation",
            ]
        )
        == 0
    )
    args, settings = cli.generate.call_args.args
    assert args.check_only and args.no_corrections and args.output_dir is None
    assert not (args.run_hooks or args.record_generation or args.keep_plots)
    assert args.schematic == cli.pcb.with_suffix(".kicad_sch")
    assert args.variant == "" and args.layers is None
    assert not settings["gerber"]["force_drc"] and not settings["gerber"]["fill_zones"]


def test_explicit_default_reaches_variant_selection(cli: SimpleNamespace) -> None:
    """Only the loaded board can tell whether a named Default exists."""
    assert (
        cli.main(["generate", cli.pcb.name, "--check-only", "--variant", "Default"])
        == 0
    )
    assert cli.generate.call_args.args[0].variant == "Default"


@pytest.mark.parametrize(
    "source",
    [
        "{",
        "[]",
        '{"general":null}',
        '{"gerber":{"plot_values":"false"}}',
        '{"hooks":{"pre_script":[]}}',
        '{"hooks":{"timeout_seconds":false}}',
        '{"jlcfootprint":true}',
    ],
)
def test_invalid_settings_stop_before_generation(
    cli: SimpleNamespace, source: str
) -> None:
    """Bad settings must not silently select the defaults or cause a repair write."""
    config = Path("production.json")
    config.write_text(source, encoding="utf-8")
    assert (
        cli.main(["generate", cli.pcb.name, "--check-only", "--settings", config.name])
        == 2
    )
    assert config.read_text(encoding="utf-8") == source
    cli.generate.assert_not_called()


def test_usage_and_runtime_errors(
    cli: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    """Distinguish missing arguments from a runtime failure with an actionable message."""
    assert cli.main(["generate", cli.pcb.name]) == 2
    cli.generate.assert_not_called()
    cli.generate.side_effect = RuntimeError("Stale review")
    assert cli.main(["generate", cli.pcb.name, "--output-dir", "target"]) == 1
    errors = capsys.readouterr().err
    assert "--output-dir" in errors and "Stale review" in errors
    assert "Traceback" not in errors


@pytest.mark.parametrize(
    "command", [["generate", "board.kicad_pcb"], ["database", "download"]]
)
def test_verbose_reports_failure_traceback(
    cli: SimpleNamespace, command: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """Show the failing call site on request while retaining the failure status."""
    operation = cli.generate if command[0] == "generate" else cli.download
    operation.side_effect = RuntimeError("unexpected failure")
    assert cli.main([*command, "--output-dir", "target", "--verbose"]) == 1
    errors = capsys.readouterr().err
    assert "Traceback (most recent call last)" in errors
    assert "RuntimeError: unexpected failure" in errors
    assert f"{command[0]} failed: unexpected failure" in errors


def test_global_verbose_preserves_dependency_hint(
    cli: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    """A global verbose option also works for a failure importing a dependency."""
    cli.generate.side_effect = ImportError("pcbnew")
    assert cli.main(["--verbose", "generate", cli.pcb.name, "--check-only"]) == 1
    errors = capsys.readouterr().err
    assert "ImportError: pcbnew" in errors
    assert "Use KiCad Python" in errors


def test_download_exit_status(cli: SimpleNamespace, tmp_path: Path) -> None:
    """Download the selected catalog alone and propagate download failures."""
    command = [
        "database",
        "download",
        "--output-dir",
        "cache",
        "--library",
        "basic-preferred",
    ]
    assert cli.main(command) == 0
    cli.download.assert_called_once_with("basic-preferred", tmp_path / "cache")
    cli.download.side_effect = OSError("Download unavailable")
    assert cli.main(command) == 1
    cli.generate.assert_not_called()

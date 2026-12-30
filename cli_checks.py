"""Check the saved schematic and a private copy of the prepared board with KiCad."""

from __future__ import annotations

from collections.abc import Sequence
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from typing import Optional, Protocol

from .generation_review import Finding, Severity
from .kicad_backend import BoardBackend
from .schematic_safety import collect_schematic_hierarchy, resolve_project_schematics


class PreparedBackend(BoardBackend, Protocol):
    """A standalone backend that can send the prepared copper to DRC."""

    def save_prepared_board(self, path: Path) -> None:
        """Write a disposable copy while retaining the original board identity."""
        ...


def _invoke(
    command: list[str], project: Optional[Path] = None
) -> subprocess.CompletedProcess[str]:
    """Bound the wait even if a KiCad process cannot finish unattended."""
    env = None
    if project is not None:
        env = {**os.environ, "JLCPCB_CHECK_PROJECT_DIR": project.as_posix()}
    try:
        return subprocess.run(
            command,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )
    except FileNotFoundError as error:
        raise RuntimeError(
            f"{error}. Set KICAD_CLI to the full path of the matching kicad-cli executable."
        ) from error


def _check_version(executable: str, bindings: str) -> None:
    """Refuse a different KiCad installation or one without CLI rule checks."""
    major = bindings.partition(".")[0]
    if int(major) < 8:
        raise RuntimeError(
            "Running ERC or DRC with kicad-cli requires KiCad 8 or newer."
        )
    version = _invoke([executable, "version"])
    if version.returncode or not version.stdout.strip().startswith(major + "."):
        found = version.stderr.strip() or version.stdout.strip() or "unknown version"
        raise RuntimeError(
            f"Expected kicad-cli {major}.x for KiCad {bindings}, got {found}. "
            "Set KICAD_CLI to the matching executable."
        )


def _copy_library_table(source: Path, destination: Path) -> None:
    """Keep relative library URIs pointed at the original project's resources."""
    # KiCad sets KIPRJMOD to the scratch directory. Substitute a child-only
    # variable so the original path never needs quoting inside an S-expression.
    destination.write_bytes(
        source.read_bytes().replace(b"${KIPRJMOD}", b"${JLCPCB_CHECK_PROJECT_DIR}")
    )


def _prepared_board(backend: PreparedBackend, path: Path, directory: Path) -> Path:
    """Check the actual zone fills, retaining the board's project and custom rules."""
    destination = directory / path.name
    for suffix in (".kicad_pro", ".kicad_dru"):
        source = path.with_suffix(suffix)
        if source.exists() or source.is_symlink():
            shutil.copyfile(source, destination.with_suffix(suffix))
    table = path.parent / "fp-lib-table"
    if table.exists() or table.is_symlink():
        _copy_library_table(table, directory / table.name)
    backend.save_prepared_board(destination)
    return destination


def erc_inputs(root: Optional[Path]) -> list[Path]:
    """Identify the root first, then its sheets and optional project files."""
    if root is None:
        return []
    root = Path(os.path.abspath(root))
    sheets = collect_schematic_hierarchy(str(root))
    # KiCad 10 opens the other top-level sheets when this is a project root.
    roots = resolve_project_schematics(str(root.parent), root.name)
    if str(root) in roots:
        for other in roots:
            if other != str(root):
                sheets.extend(collect_schematic_hierarchy(other))
    paths = dict.fromkeys(map(Path, sheets))
    return [*paths, root.with_suffix(".kicad_pro"), root.parent / "sym-lib-table"]


def _private_schematic(inputs: Sequence[Path], directory: Path) -> Path:
    """Isolate KiCad's .kicad_prl writes while preserving relative sheet paths."""
    base = Path(os.path.commonpath([path.parent for path in inputs]))
    for path in inputs:
        if path.suffix != ".kicad_sch" and not (path.exists() or path.is_symlink()):
            continue
        destination = directory / path.relative_to(base)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if path.name == "sym-lib-table":
            _copy_library_table(path, destination)
        else:
            shutil.copyfile(path, destination)
    return directory / inputs[0].relative_to(base)


def _check(
    executable: str, name: str, source: Path, directory: Path, project: Path
) -> list[Finding]:
    """Keep violations distinct from a failed invocation or a missing report."""
    if not source.is_file():
        raise FileNotFoundError(f"{name} input not found: {source}")
    report = directory / f"{name}.rpt"
    result = _invoke(
        [
            executable,
            "pcb" if name == "DRC" else "sch",
            name.lower(),
            "--severity-error",
            "--exit-code-violations",
            "--output",
            str(report),
            str(source.absolute()),
        ],
        project,
    )
    if result.returncode not in (0, 5):
        message = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"kicad-cli exited with code {result.returncode}: {message}")
    if not report.is_file() or not report.stat().st_size:
        raise RuntimeError(f"kicad-cli produced no {name} report.")
    if result.returncode == 0:
        return []
    return [
        Finding(
            Severity.ERROR,
            name,
            f"{name} found error violations",
            report.read_text(encoding="utf-8", errors="replace"),
        )
    ]


def run_checks(
    backend: PreparedBackend,
    board_path: Path,
    schematic: Sequence[Path],
    *,
    drc: bool,
) -> list[Finding]:
    """Run requested checks without saving anything into the source project."""
    if not schematic and not drc:
        return []
    executable = os.environ.get("KICAD_CLI") or "kicad-cli"
    findings = []
    stage = "kicad-cli"
    try:
        _check_version(executable, backend.capabilities.kicad_version)
        with TemporaryDirectory(prefix="jlcpcb-checks-") as scratch:
            directory = Path(scratch)
            if schematic:
                stage = "ERC"
                root = _private_schematic(schematic, directory / "schematic")
                findings.extend(
                    _check(executable, stage, root, directory, schematic[0].parent)
                )
            if drc:
                stage = "DRC"
                prepared = _prepared_board(backend, board_path, directory)
                findings.extend(
                    _check(executable, stage, prepared, directory, board_path.parent)
                )
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        findings.append(Finding(Severity.ERROR, stage, f"{stage} failed: {error}"))
    return findings

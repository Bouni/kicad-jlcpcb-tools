"""The DRC report gives KiCad's error violations with their messages."""

from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from .wx_harness import load_siblings

REPORT = """** Drc report for board.kicad_pcb **
** Created on 2026-10-10T09:00:00+0000 **

** Found 3 DRC violations **
[clearance]: Clearance violation (netclass 'Default' clearance 0.2000 mm; actual 0.1500 mm)
    Rule: netclass 'Default'; error
    @(10.0000 mm, 20.0000 mm): Track [GND] on F.Cu, length 5.0000 mm
    @(10.1500 mm, 20.0000 mm): Pad 1 [+3V3] of C3 on F.Cu
[silk_overlap]: Silkscreen overlap
    Rule: board setup constraints silk; warning
    @(12.0000 mm, 21.0000 mm): Reference field of R4 on F.Silkscreen
[courtyards_overlap]: Courtyards overlap
    Local override; error
    @(30.0000 mm, 40.0000 mm): Footprint U2
    @(31.0000 mm, 40.0000 mm): Footprint C9

** Found 0 unconnected pads **

** End of Report **
"""


@pytest.fixture
def kicad_drc() -> Iterator[ModuleType]:
    """Load the real DRC helpers as a plugin sibling."""
    with load_siblings("kicad_drc_tests", ("kicad_drc",), {}) as loaded:
        yield loaded["kicad_drc"]


def _writer(report: str, written: list[Path]) -> Callable[[str], None]:
    """Write the given report text wherever KiCad is asked to write one."""

    def write_report(path: str) -> None:
        written.append(Path(path))
        Path(path).write_text(report, encoding="utf-8")

    return write_report


def test_error_violations_return_count_and_messages(
    kicad_drc: ModuleType, tmp_path: Path
) -> None:
    """Only error-severity blocks count, each with its code and message."""
    written: list[Path] = []
    found = kicad_drc.error_violations(_writer(REPORT, written), str(tmp_path))

    assert found == (
        2,
        [
            "[clearance]: Clearance violation (netclass 'Default' clearance "
            "0.2000 mm; actual 0.1500 mm)",
            "[courtyards_overlap]: Courtyards overlap",
        ],
    )
    assert written and not any(path.exists() for path in written)


def test_clean_report_returns_no_violations(
    kicad_drc: ModuleType, tmp_path: Path
) -> None:
    """A report with no violations returns a zero count and no messages."""
    report = "** Found 0 DRC violations **\n\n** End of Report **\n"
    found = kicad_drc.error_violations(_writer(report, []), str(tmp_path))

    assert found == (0, [])


def test_report_without_severities_counts_every_violation(
    kicad_drc: ModuleType, tmp_path: Path
) -> None:
    """Without per-item severity the total is returned, with no messages."""
    report = "** Found 4 DRC violations **\n\n** End of Report **\n"
    found = kicad_drc.error_violations(_writer(report, []), str(tmp_path))

    assert found == (4, [])


UNLABELLED = """** Found 3 DRC violations **
[clearance]: Clearance violation (netclass 'Default' clearance 0.2000 mm; actual 0.1500 mm)
    Rule: netclass 'Default'
    @(10.0000 mm, 20.0000 mm): Track [GND] on F.Cu, length 5.0000 mm
[silk_overlap]: Silkscreen overlap
    Rule: board setup constraints silk; warning
[hole_clearance]: Hole clearance violation
    @(30.0000 mm, 40.0000 mm): Via [GND]

** End of Report **
"""


def test_a_violation_without_a_severity_counts_as_an_error(kicad_drc, tmp_path):
    """A block KiCad gives no severity is never taken for a clean board."""
    written: list[Path] = []
    found = kicad_drc.error_violations(_writer(UNLABELLED, written), str(tmp_path))

    assert found == (
        2,
        [
            "[clearance]: Clearance violation (netclass 'Default' clearance "
            "0.2000 mm; actual 0.1500 mm)",
            "[hole_clearance]: Hole clearance violation",
        ],
    )


# An excerpt of the report KiCad 7.0.11 writes for a board with one clearance
# error: KiCad 7 writes "Severity: error" where KiCad 8 and later write "error".
KICAD7_REPORT = """** Drc report for /tmp/violation.kicad_pcb **
** Created on 2026-10-12 20:51:21 **

** Found 3 DRC violations **
[lib_footprint_issues]: The current configuration does not include the library 'UserPaths'.
    Local override; Severity: warning
    @(108.0000 mm, 108.0000 mm): Footprint R1
[clearance]: Clearance violation (netclass 'Default' clearance 0.2000 mm; actual 0.1500 mm)
    Rule: netclass 'Default'; Severity: error
    @(104.0000 mm, 126.0000 mm): Track [A] on F.Cu, length 8.0000 mm
    @(104.0000 mm, 126.3500 mm): Track [B] on F.Cu, length 8.0000 mm
[track_dangling]: Track has unconnected end
    Local override; Severity: warning
    @(104.0000 mm, 126.0000 mm): Track [A] on F.Cu, length 8.0000 mm

** Found 0 unconnected pads **

** Found 0 Footprint errors **

** End of Report **
"""


@pytest.mark.parametrize(
    "report, expected",
    [
        pytest.param(
            KICAD7_REPORT,
            (
                1,
                [
                    "[clearance]: Clearance violation (netclass 'Default' clearance "
                    "0.2000 mm; actual 0.1500 mm)"
                ],
            ),
            id="error",
        ),
        pytest.param(
            KICAD7_REPORT.replace("Severity: error", "Severity: warning"),
            (0, []),
            id="warnings-only",
        ),
    ],
)
def test_kicad7_warnings_are_not_errors(
    kicad_drc: ModuleType, tmp_path: Path, report: str, expected: Any
) -> None:
    """KiCad 7's errors count and its warnings do not, as on later KiCads."""
    found = kicad_drc.error_violations(_writer(report, []), str(tmp_path))

    assert found == expected


def test_an_empty_report_is_not_a_clean_board(
    kicad_drc: ModuleType, tmp_path: Path
) -> None:
    """KiCad says nothing of a report it could not write."""
    with pytest.raises(RuntimeError, match="created but empty"):
        kicad_drc.error_violations(_writer("", []), str(tmp_path))
    assert list(tmp_path.iterdir()) == []


def test_a_check_that_fails_raises_and_leaves_no_report(
    kicad_drc: ModuleType, tmp_path: Path
) -> None:
    """KiCad can fail after it has written part of the report."""
    written: list[Path] = []
    write = _writer(REPORT, written)

    def fail(path: str) -> None:
        write(path)
        raise RuntimeError("WriteDRCReport returned failure")

    with pytest.raises(RuntimeError, match="WriteDRCReport returned failure"):
        kicad_drc.error_violations(fail, str(tmp_path))
    assert written and not any(path.exists() for path in written)
    assert list(tmp_path.iterdir()) == []

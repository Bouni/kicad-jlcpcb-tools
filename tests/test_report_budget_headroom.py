"""The headroom report finds near-limit samples in lane JUnit and never fails."""

import json
import os
from pathlib import Path
import subprocess
import sys
from xml.etree import ElementTree as ET

import pytest

from scripts import report_budget_headroom as report


def write_junit(path: Path, cases: dict[str, dict[str, object]]) -> None:
    """Write properties as pytest does: str(value) of what the test recorded."""
    suite = ET.Element("testsuite", tests=str(len(cases)))
    for name, properties in cases.items():
        module, test = name.split("::")
        case = ET.SubElement(suite, "testcase", classname=f"tests.{module}", name=test)
        recorded = ET.SubElement(case, "properties")
        for key, value in properties.items():
            ET.SubElement(recorded, "property", name=key, value=str(value))
    path.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(suite).write(path, encoding="utf-8", xml_declaration=True)


def lane(tmp_path: Path) -> Path:
    """One lane directory: a near-limit sample of each recorded shape."""
    artifacts = tmp_path / "native-wx-0"
    spacing = {"case": "terminal-deviation", "samples": [0.12, 0.40, 0.13]}
    write_junit(
        artifacts / "pytest.xml",
        {
            "spacing::test_deviation": {
                "spacing_benchmark": json.dumps(spacing),
                "spacing_budget": {"profile": "ci", "limit_seconds": 0.5},
            },
            "spacing::test_legacy_without_limit": {
                "spacing_benchmark": json.dumps({"samples": [0.2]}),
            },
            "budget::test_open": {
                "opening_samples": [{"seconds": 0.02}, {"seconds": 0.19}],
            },
            "budget::test_configure": {
                "configure_entry_samples": [
                    {"open_seconds": 0.05, "save_close_seconds": 0.01}
                ],
            },
            "native::test_open": {
                "native_performance_samples": [
                    {
                        "cold": False,
                        "open_seconds": 0.36,
                        "save_close_seconds": 0.02,
                        "native_budget_limits_seconds": {
                            "open_seconds": 0.5,
                            "save_close_seconds": 0.5,
                        },
                    }
                ],
            },
            "plain::test_without_samples": {},
        },
    )
    # A merged report repeats its phases' cases; the worst sample counts once.
    write_junit(
        artifacts / "pytest-budgets.xml",
        {"budget::test_open": {"opening_samples": [{"seconds": 0.19}]}},
    )
    # Tests write synthetic reports of their own under the lane's basetemp.
    write_junit(
        artifacts / "pytest-work" / "case0" / "pytest.xml",
        {"budget::test_fake": {"opening_samples": [{"seconds": 9.0}]}},
    )
    return artifacts


def test_report_lists_each_near_limit_measurement_against_its_own_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Recorded limits win; fixed Python budgets use the shared 250 ms target."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert report.main([str(lane(tmp_path))]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == (
        "4 of 7 budgeted measurements at or above 70% of their limit; highest 80%."
    )
    assert lines[1:] == [
        "  spacing::test_deviation samples: 400 ms of 500 ms (80%)",
        "  spacing::test_legacy_without_limit samples: 200 ms of 250 ms (80%)",
        "  budget::test_open seconds: 190 ms of 250 ms (76%)",
        "  native::test_open open_seconds (warm): 360 ms of 500 ms (72%)",
    ]


def test_report_annotates_github_runs_and_never_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Findings become warnings and a summary table; bad input is only noted."""
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    broken = tmp_path / "broken" / "pytest.xml"
    broken.parent.mkdir()
    broken.write_text("<testsuite", encoding="utf-8")
    arguments = ["--threshold", "0.79", "--label", "native-wx-0"]
    assert report.main([*arguments, str(lane(tmp_path)), str(broken)]) == 0
    output = capsys.readouterr().out
    assert output.startswith(f"Skipped unreadable report {broken}: ")
    assert output.count("::warning title=Timing headroom native-wx-0::") == 2
    assert "samples: 400 ms of 500 ms (80%25)" in output
    table = summary.read_text(encoding="utf-8")
    assert "| spacing::test_deviation | samples | 400 | 500 | 80% |" in table
    assert "budget::test_open" not in table

    assert report.main([str(tmp_path / "missing")]) == 0
    assert capsys.readouterr().out == "No budgeted timing samples found.\n"


def test_report_runs_on_a_bare_python(tmp_path: Path) -> None:
    """CI runs the report on the runner's own python3, outside the lane's venv."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GITHUB_") and key != "PYTHONPATH"
    }
    result = subprocess.run(
        [
            sys.executable,
            "-S",
            "-m",
            "scripts.report_budget_headroom",
            str(lane(tmp_path)),
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("4 of 7 budgeted measurements"), result.stdout

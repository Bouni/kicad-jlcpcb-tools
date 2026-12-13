"""Report recorded timing samples that use most of their limit, without failing.

Run from the repository root on one or more JUnit files or lane artifact
directories (searched for pytest*.xml):

    python3 -m scripts.report_budget_headroom [--threshold 0.7] PATH...

The budget tests record every raw sample with record_property, so a margin
that is shrinking shows up here before the budget fails. Under GitHub Actions
each finding is also a warning annotation and a row in the job summary.
"""

import argparse
import ast
from collections.abc import Iterator
import json
import os
from pathlib import Path
import sys
from typing import Any, Optional
from xml.etree import ElementTree as ET

from tests.impedance_performance_fixtures import PERFORMANCE_BUDGET_SECONDS

# The Python-only budgets record raw samples but not their fixed limit.
_FIXED_LIMIT_FIELDS = {
    "opening_samples": ("seconds",),
    "save_close_samples": ("seconds",),
    "configure_entry_samples": ("open_seconds", "save_close_seconds"),
}


def _parse(text: str) -> Any:
    """Read a property value: pytest writes str(value), so mostly Python repr."""
    try:
        return json.loads(text)
    except ValueError:
        pass
    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return None


def _number(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _dicts(value: Any) -> list[dict[str, Any]]:
    items = value if isinstance(value, list) else [value]
    return [item for item in items if isinstance(item, dict)]


def budgeted_samples(case: ET.Element) -> Iterator[tuple[str, float, float]]:
    """Yield (field, seconds, limit) for each budgeted sample one test recorded."""
    properties: dict[str, list[Any]] = {}
    for prop in case.iter("property"):
        properties.setdefault(prop.get("name", ""), []).append(
            _parse(prop.get("value", ""))
        )
    spacing_limit = PERFORMANCE_BUDGET_SECONDS
    for budget in _dicts(properties.get("spacing_budget", [])):
        spacing_limit = _number(budget.get("limit_seconds")) or spacing_limit
    for benchmark in properties.get("spacing_benchmark", []):
        for evidence in _dicts(benchmark):
            for value in evidence.get("samples", []):
                seconds = _number(value)
                if seconds is not None:
                    yield "samples", seconds, spacing_limit
    for name, fields in _FIXED_LIMIT_FIELDS.items():
        for recorded in properties.get(name, []):
            for sample in _dicts(recorded):
                for field in fields:
                    seconds = _number(sample.get(field))
                    if seconds is not None:
                        yield field, seconds, PERFORMANCE_BUDGET_SECONDS
    for recorded in properties.get("native_performance_samples", []):
        for sample in _dicts(recorded):
            limits = sample.get("native_budget_limits_seconds")
            if not isinstance(limits, dict):
                continue
            for field, limit in limits.items():
                seconds, limit = _number(sample.get(field)), _number(limit)
                if seconds is not None and limit:
                    if field == "open_seconds" and "cold" in sample:
                        field += " (cold)" if sample["cold"] else " (warm)"
                    yield field, seconds, limit


def junit_files(paths: list[Path]) -> Iterator[Path]:
    """Expand directories to the lane's own pytest JUnit reports beneath them.

    Lanes keep pytest's --basetemp in a pytest-work directory, where tests write
    synthetic reports of their own; those are not lane results.
    """
    for path in paths:
        if path.is_dir():
            yield from sorted(
                report
                for report in path.rglob("pytest*.xml")
                if "pytest-work" not in report.relative_to(path).parts
            )
        elif path.is_file():
            yield path


Worst = dict[tuple[str, str], tuple[float, float, float]]


def worst_samples(paths: list[Path]) -> tuple[Worst, list[str]]:
    """Keep the highest share of its limit per test and field across all reports."""
    worst: Worst = {}
    problems = []
    for path in junit_files(paths):
        try:
            root = ET.parse(path).getroot()  # noqa: S314 - our own pytest reports
        except (ET.ParseError, OSError) as error:
            problems.append(f"{path}: {error}")
            continue
        for case in root.iter("testcase"):
            module = (case.get("classname") or "").rsplit(".", 1)[-1]
            test = f"{module}::{case.get('name')}"
            for field, seconds, limit in budgeted_samples(case):
                current = worst.get((test, field))
                if current is None or seconds / limit > current[0]:
                    worst[(test, field)] = (seconds / limit, seconds, limit)
    return worst, problems


def _say(text: str) -> None:
    sys.stdout.write(text + "\n")


def main(argv: Optional[list[str]] = None) -> int:
    """Print the report; always succeed, since it only gives early notice."""
    parser = argparse.ArgumentParser(
        description="Report timing samples near their budget limits."
    )
    parser.add_argument("paths", nargs="+", type=Path)
    parser.add_argument("--threshold", type=float, default=0.7)
    parser.add_argument("--label", default="", help="lane name for annotations")
    arguments = parser.parse_args(argv)
    worst, problems = worst_samples(arguments.paths)
    for problem in problems:
        _say(f"Skipped unreadable report {problem}")
    if not worst:
        _say("No budgeted timing samples found.")
        return 0
    ranked = sorted(worst.items(), key=lambda item: item[1][0], reverse=True)
    flagged = [item for item in ranked if item[1][0] >= arguments.threshold]
    prefix = f"{arguments.label}: " if arguments.label else ""
    _say(
        f"{prefix}{len(flagged)} of {len(worst)} budgeted measurements at or above "
        f"{arguments.threshold:.0%} of their limit; highest {ranked[0][1][0]:.0%}."
    )
    rows = []
    for (test, field), (share, seconds, limit) in flagged:
        line = (
            f"{test} {field}: {seconds * 1000:.0f} ms of {limit * 1000:.0f} ms "
            f"({share:.0%})"
        )
        _say(f"  {line}")
        rows.append(
            f"| {test} | {field} | {seconds * 1000:.0f} | {limit * 1000:.0f} | {share:.0%} |"
        )
        if os.environ.get("GITHUB_ACTIONS") == "true":
            message = line.replace("%", "%25")
            _say(f"::warning title=Timing headroom {arguments.label}::{message}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary and rows:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(
                f"### Timing samples at or above {arguments.threshold:.0%} of "
                f"their limit {arguments.label}\n\n"
                "| Test | Measurement | Worst (ms) | Limit (ms) | Share |\n"
                "| --- | --- | ---: | ---: | ---: |\n" + "\n".join(rows) + "\n\n"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())

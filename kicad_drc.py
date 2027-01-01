"""Read the error violations out of KiCad's design rule check report."""

from __future__ import annotations

from collections.abc import Callable
import contextlib
import logging
import os
import re
import tempfile

logger = logging.getLogger(__name__)


def parse_drc_report(report_path: str) -> tuple[int, list[str]]:
    """Parse KiCad text DRC report and return error count plus error messages."""
    with open(report_path, encoding="utf-8") as report_file:
        report_text = report_file.read()

    section_match = re.search(
        r"\*\* Found \d+ DRC violations \*\*(.*?)(?:\n\*\* Found \d+ unconnected pads \*\*|\n\*\* End of Report \*\*)",
        report_text,
        flags=re.DOTALL,
    )
    violations_section = section_match.group(1) if section_match else report_text

    header_matches = list(
        re.finditer(r"(?m)^\[(?P<code>[^\]]+)\]:\s*(?P<message>.*)$", violations_section)
    )

    if header_matches:
        error_messages: list[str] = []
        warning_count = 0
        unknown_count = 0

        for index, header in enumerate(header_matches):
            start = header.start()
            end = (
                header_matches[index + 1].start()
                if index + 1 < len(header_matches)
                else len(violations_section)
            )
            block = violations_section[start:end]
            # KiCad 7 writes "; Severity: error"; KiCad 8 and later write "; error".
            severity_match = re.search(
                r";\s*(?:Severity:\s*)?(error|warning)\b", block, flags=re.IGNORECASE
            )
            # A block without a severity counts as an error, so a report KiCad
            # writes in another format is never taken for a clean board.
            severity = severity_match.group(1).lower() if severity_match else "unknown"

            if severity == "unknown":
                unknown_count += 1
            if severity in ("error", "unknown"):
                code = header.group("code").strip()
                message = header.group("message").strip()
                error_messages.append(f"[{code}]: {message}")
            elif severity == "warning":
                warning_count += 1

        logger.info(
            "Parsed %d DRC violation blocks; %d error-severity, %d warning-severity, %d unknown-severity",
            len(header_matches),
            len(error_messages) - unknown_count,
            warning_count,
            unknown_count,
        )
        return len(error_messages), error_messages

    match = re.search(r"\*\* Found (\d+) DRC violations \*\*", report_text)
    if not match:
        raise RuntimeError("Could not parse DRC violation count from report")

    logger.warning(
        "DRC report did not contain per-item severity fields; falling back to total violations count"
    )

    return int(match.group(1)), []


def error_violations(
    write_report: Callable[[str], None], folder: str
) -> tuple[int, list[str]]:
    """Return the count and the messages of the errors in KiCad's report.

    ``write_report`` runs the check and writes its report to the path it is
    given, in ``folder``, where it is removed again. A violation the report
    gives no severity counts as an error. The messages are empty, while the
    count is not, when the report lists the violation total but no violations.
    """
    handle, report_path = tempfile.mkstemp(suffix=".rpt", dir=folder)
    os.close(handle)
    try:
        write_report(report_path)
        if not os.path.getsize(report_path):
            raise RuntimeError("DRC report file was created but empty")
        try:
            count, messages = parse_drc_report(report_path)
        except Exception as exc:
            raise RuntimeError("Failed to parse DRC report") from exc
    finally:
        with contextlib.suppress(OSError):
            os.remove(report_path)
    if messages:
        logger.warning("First %d DRC error(s):", min(10, len(messages)))
        for message in messages[:10]:
            logger.warning("  %s", message)
    return count, messages

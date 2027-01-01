"""Findings from the checks that run before fabrication files are generated.

Each check's result becomes a list of findings. Generation collects the
findings of every check, then asks for one decision in the review pane when
any of them needs one. Nothing here prompts or imports wx.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import enum
import logging
import re
from typing import Optional

from .bom_csv import BomGroup
from .copper_zones import EmptyCopperZone
from .jlcfootprint.report import OWN_RULE, CplPlacement
from .jlcfootprint.verdicts import FAILED, PENDING, StoredVerdict
from .value_normalize import (
    CAPACITANCE,
    INDUCTANCE,
    RESISTANCE,
    Quantity,
    canonicalize,
    fold_signs,
    quantity_for_reference,
    whole_value,
)


class Severity(enum.IntEnum):
    """How much a finding matters, most severe first."""

    ERROR = 0  # a serious issue, likely to cost a board
    WARNING = 1  # worth a look before generating
    INFO = 2  # logged; listed only when the pane opens for something else


HEADINGS = {
    Severity.ERROR: "Serious issues",
    Severity.WARNING: "Warnings",
    Severity.INFO: "Info",
}


@dataclass(frozen=True)
class Finding:
    """One thing a check found, as the review pane lists it."""

    severity: Severity
    check: str  # display name of the check, e.g. "DRC"
    title: str  # the list row's single line
    detail: str = ""  # shown below the list when the row is selected
    references: tuple[str, ...] = ()  # footprint references, empty when none


_PLACEHOLDER_DETAIL = (
    "The order-number setting is on, so JLCPCB expects exactly one place on "
    "the silkscreen for its order or serial number: the text JLCJLCJLCJLC, a "
    "filled 5, 8 or 10 mm square for a 2D barcode, or a filled 10 x 2 mm "
    "rectangle for a serial number."
)


def value_mismatch_findings(
    groups: Mapping[str, Mapping[str, Sequence[str]]],
) -> list[Finding]:
    """Warn once for each LCSC number assigned to parts with different values.

    ``groups`` maps each such number to its values, and each value to the
    references that carry it.
    """
    findings = []
    for lcsc, values in groups.items():
        listed = "; ".join(
            f"{value} on {', '.join(references)}"
            for value, references in values.items()
        )
        # The title is cut off in the pane when a value has many parts, so the
        # detail lists each value on its own line.
        by_value = "\n".join(
            f"{value}: {', '.join(references)}" for value, references in values.items()
        )
        findings.append(
            Finding(
                Severity.WARNING,
                "Part values",
                f"{lcsc}: {listed}",
                f"These parts share LCSC number {lcsc} but have different values, "
                "so at least one of them is probably assigned the wrong part."
                f"\n\n{by_value}",
                tuple(ref for references in values.values() for ref in references),
            )
        )
    return findings


# Broad categories also contain arrays, adjustable parts and transformers.
# Restrict comparisons to catalog classes with one fixed nominal value.
_PASSIVE_CLASSES = {
    ("Resistors", "Chip Resistor - Surface Mount"): RESISTANCE,
    ("Resistors", "Through Hole Resistors"): RESISTANCE,
    ("Resistors", "Current Sense Resistors / Shunt Resistors"): RESISTANCE,
    ("Resistors", "Current Sense Resistors/Shunt Resistors"): RESISTANCE,
    ("Capacitors", "Multilayer Ceramic Capacitors MLCC - SMD/SMT"): CAPACITANCE,
    ("Capacitors", "Multilayer Ceramic Capacitors MLCC - Leaded"): CAPACITANCE,
    ("Capacitors", "Aluminum Electrolytic Capacitors - SMD"): CAPACITANCE,
    ("Capacitors", "Aluminum Electrolytic Capacitors - Leaded"): CAPACITANCE,
    ("Capacitors", "Tantalum Capacitors"): CAPACITANCE,
    ("Capacitors", "Film Capacitors"): CAPACITANCE,
    ("Capacitors", "Polypropylene Film Capacitors (CBB)"): CAPACITANCE,
    ("Capacitors", "Through Hole Ceramic Capacitors"): CAPACITANCE,
    ("Capacitors", "Hybrid Aluminum Electrolytic Capacitors"): CAPACITANCE,
    ("Capacitors", "Polymer Aluminum Capacitors"): CAPACITANCE,
    ("Inductors, Coils, Chokes", "Inductors (SMD)"): INDUCTANCE,
    ("Inductors, Coils, Chokes", "Power Inductors"): INDUCTANCE,
    ("Inductors, Coils, Chokes", "Molding Power Inductors"): INDUCTANCE,
    (
        "Inductors, Coils, Chokes",
        "Color Ring Inductors / Through Hole Inductors",
    ): INDUCTANCE,
}


def _catalog_nominal(description: str, quantity: Quantity) -> Optional[str]:
    """Require a single, standalone catalog value with an explicit unit."""
    # Look for competing values before parsing. A range or tolerance must
    # never make a second number look like the nominal. Hz is not henries.
    text = fold_signs(description)
    tokens = [
        token
        for token in text.split()
        if re.search(rf"{quantity.symbol}(?![A-Za-z])", token, re.IGNORECASE)
    ]
    if len(tokens) != 1 or not whole_value(tokens[0]):
        return None
    before, _, after = text.partition(tokens[0])
    # A following negative temperature rating is independent of the value.
    if re.search(r"(?:[~～–—±/<>≤≥-]|\bto)\s*$", before, re.IGNORECASE) or re.match(
        r"\s*(?:[~～–—/<>≤≥]|-(?!\d+(?:℃|°C))|to\b)", after, re.IGNORECASE
    ):
        return None
    return canonicalize(tokens[0], quantity)


def passive_value_findings(
    groups: Sequence[BomGroup], lookup: Callable[[str], Optional[Mapping[str, str]]]
) -> list[Finding]:
    """Compare the output BOM. A lookup returns None for an unavailable catalog."""
    findings = []
    unchecked = []
    unavailable = []
    for group in groups:
        if not group.lcsc:
            continue
        refs = {
            ref: expected
            for ref in group.references
            if (expected := quantity_for_reference(ref)) is not None
        }
        if not refs:
            continue
        details = lookup(group.lcsc)
        if details is None:
            unavailable.extend(refs)
            continue
        quantity = _PASSIVE_CLASSES.get(
            (details.get("category"), details.get("subcategory"))
        )
        if quantity is None:
            unchecked.extend(refs)
            continue
        description = details.get("description")
        catalog = (
            _catalog_nominal(description, quantity)
            if isinstance(description, str)
            else None
        )
        # With no resistance value we cannot rule out a zero-ohm jumper.
        if quantity == RESISTANCE and catalog is None:
            unchecked.extend(refs)
            continue

        # A jumper marked 0R can occupy an inductor slot. If the BOM still
        # specifies an inductance (or capacitance), flag the substitution.
        conflicts = tuple(
            ref
            for ref, expected in refs.items()
            if expected != quantity
            and (catalog != "0Ω" or canonicalize(group.comment, expected) is not None)
        )
        if conflicts:
            findings.append(
                Finding(
                    Severity.WARNING,
                    "Part types",
                    f"{group.lcsc}: unexpected component type on {', '.join(conflicts)}",
                    f"The catalog lists {group.lcsc} under {details['category']}. "
                    "The reference designators indicate a different "
                    "type of component. Check the assignment before ordering.",
                    conflicts,
                )
            )
        matched = tuple(ref for ref, expected in refs.items() if expected == quantity)
        if not matched:
            continue
        board = canonicalize(group.comment, quantity)
        if board is None or catalog is None:
            unchecked.extend(matched)
        elif board != catalog:
            findings.append(
                Finding(
                    Severity.WARNING,
                    "Part values",
                    f"{group.lcsc}: BOM {board}, catalog {catalog} on {', '.join(matched)}",
                    f"The BOM specifies {board}. The local catalog lists {group.lcsc} "
                    f"as {catalog}. Cancel to check the value or choose a different "
                    "part. Generate anyway keeps the current assignment.",
                    matched,
                )
            )
    if unavailable:
        findings.append(
            Finding(
                Severity.INFO,
                "Part values",
                "The parts catalog is unavailable. Some passive values were not checked.",
                "Download the parts catalog or wait for its update to finish, "
                "then run Generate again.",
                tuple(unavailable),
            )
        )
    if unchecked:
        findings.append(
            Finding(
                Severity.INFO,
                "Part values",
                f"Unchecked passive values on {', '.join(unchecked)}",
                "The board value or local catalog entry could not be compared "
                "reliably. Check these assignments before ordering.",
                tuple(unchecked),
            )
        )
    return findings


def placeholder_findings(count: int) -> list[Finding]:
    """Warn unless the silkscreen holds exactly one order-number placeholder."""
    if count == 1:
        return []
    if count == 0:
        title = "No order-number placeholder (JLCJLCJLCJLC) on silkscreen"
    else:
        title = f"{count} order-number placeholders on silkscreen"
    return [Finding(Severity.WARNING, "Order number", title, _PLACEHOLDER_DETAIL)]


def empty_zone_findings(pours: Sequence[EmptyCopperZone]) -> list[Finding]:
    """Flag missing copper using the native item type copied during preparation."""
    findings = []
    for pour in pours:
        teardrop = pour.is_teardrop is True
        kind = "Generated teardrop" if teardrop else "Copper zone"
        subject = "This generated teardrop" if teardrop else "This zone"
        findings.append(
            Finding(
                Severity.ERROR,
                "Copper zones",
                f"{kind} {pour.label} has no fill",
                f"{subject} contains no filled copper. "
                "Plotting now ships the board without that copper.",
            )
        )
    return findings


def drc_findings(count: int, messages: Sequence[str]) -> list[Finding]:
    """Report DRC's error violations as one finding that lists their messages."""
    if count <= 0:
        return []
    noun = "violation" if count == 1 else "violations"
    # WriteDRCReport, the DRC the window runs, doesn't apply KiCad's exclusions.
    detail = (
        "Resolve DRC errors before manufacturing whenever possible. Errors you "
        "excluded in KiCad are listed too."
    )
    if messages:
        detail += "\n\n" + "\n".join(messages)
    return [Finding(Severity.ERROR, "DRC", f"DRC found {count} error {noun}", detail)]


def drc_failed_finding(reason: str) -> Finding:
    """Report that the forced DRC could not run, so the board went unchecked."""
    lines = reason.strip().splitlines()
    return Finding(
        Severity.ERROR,
        "DRC",
        f"DRC couldn't run: {lines[0]}" if lines else "DRC couldn't run",
        "The forced DRC check did not run, so this board has not been checked."
        + (f"\n\n{reason.strip()}" if lines else ""),
    )


# The name the footprint check's findings carry.
JLC_CHECK = "JLC footprints"


def jlc_placement_findings(
    groups: Mapping[CplPlacement, tuple[str, ...]],
) -> list[Finding]:
    """Report what the user should know of the parts JLC's footprints placed.

    There is at most one finding for each group of parts placed alike: that the
    check left them to the correction rules, or that they will look odd in JLC's
    preview.
    """
    findings = []
    for placement, references in groups.items():
        verdict = placement.verdict
        if verdict is None:
            # JLC places nothing without a part number.
            continue
        if placement.problem:
            severity = _fallback_severity(verdict, placement)
            title = f"{placement.problem}; {placement.fallback}"
            detail = _fallback_detail(verdict, placement)
        elif placement.caveat:
            severity = Severity.INFO
            title = placement.caveat
            detail = f"{_part(placement)}: {verdict.notes or title}."
        else:
            continue
        findings.append(
            Finding(
                severity,
                JLC_CHECK,
                f"{_few(references)}: {title}",
                detail,
                references,
            )
        )
    return findings


def variants_not_checked_finding() -> Finding:
    """Report that the footprint check is on for a board it doesn't cover."""
    return Finding(
        Severity.INFO,
        JLC_CHECK,
        "Your correction rules place the parts, since this board has variants",
        "The setting 'Use JLC footprint data for rotations' has no effect on a "
        "board with variants.",
    )


def command_line_not_checked_finding() -> Finding:
    """Report that the footprint check is on in the settings of a command-line run."""
    return Finding(
        Severity.INFO,
        JLC_CHECK,
        "The command line does not use JLC's footprints",
        "The setting 'Use JLC footprint data for rotations' has no effect here. "
        "The placement corrections apply as they do without it.",
    )


def _few(references: Sequence[str]) -> str:
    """Name a few references, so that a title says what it is about before it is cut off."""
    if len(references) <= 4:
        return ", ".join(references)
    return f"{', '.join(references[:3])} and {len(references) - 3} more"


def _part(placement: CplPlacement) -> str:
    """Name a placed part by its number, if it has one, and its footprint."""
    return " on ".join(filter(None, (placement.lcsc, placement.footprint_name)))


def _fallback_severity(verdict: StoredVerdict, placement: CplPlacement) -> Severity:
    """Rate a part the check gives no turn by what a wrong one could cost.

    A rule turns a part, but does not make its footprint fit. One for the part
    number was made for this very part, and settles its angle; one for a name
    covers parts that JLC draws differently.
    """
    if placement.misfit:
        return Severity.ERROR
    if placement.rule is not None and placement.rule.source == OWN_RULE:
        return Severity.INFO
    if verdict.status in ("red", PENDING, FAILED):
        return Severity.ERROR
    return Severity.WARNING if placement.turn_matters else Severity.INFO


def _fallback_detail(verdict: StoredVerdict, placement: CplPlacement) -> str:
    """Explain a part the check gives no turn, and what to do about it."""
    reason = (verdict.notes or placement.problem).rstrip(".")
    done = placement.fallback[0].upper() + placement.fallback[1:]
    detail = f"{_part(placement)}: {reason}. {done}.\n\n"
    if verdict.status in (PENDING, FAILED):
        return detail + "Cancel and generate again to ask EasyEDA for what's missing."
    if verdict.status == "unknown" and not verdict.puuid:
        detail += "JLC's placement preview may have no drawing to check the angle by."
    else:
        detail += "Check these parts in JLC's placement preview before ordering."
    if placement.rule is None or placement.rule.source != OWN_RULE:
        detail += (
            " Once you know the right angle, 'Add Correction by LCSC' in the parts "
            "list saves it for the part number"
        )
        detail += ", but these parts stay listed here." if placement.misfit else "."
    return detail


def needs_review(findings: Sequence[Finding]) -> bool:
    """Whether any finding needs the user's decision; info findings never do."""
    return any(
        finding.severity in (Severity.ERROR, Severity.WARNING) for finding in findings
    )


def log_findings(logger: logging.Logger, findings: Sequence[Finding]) -> None:
    """Log info findings at INFO and the others at WARNING, in check order."""
    for finding in findings:
        log = logger.info if finding.severity == Severity.INFO else logger.warning
        log("%s: %s", finding.check, finding.title)


def group_findings(
    findings: Sequence[Finding],
) -> list[tuple[Severity, list[Finding]]]:
    """Group findings by severity, most severe first, each group in check order."""
    groups = []
    for severity in Severity:
        group = [finding for finding in findings if finding.severity == severity]
        if group:
            groups.append((severity, group))
    return groups


def summary_text(findings: Sequence[Finding]) -> str:
    """Count the findings by severity, e.g. "2 serious issues, 1 info"."""
    counts = []
    for severity, group in group_findings(findings):
        plural = "" if len(group) == 1 else "s"
        if severity == Severity.ERROR:
            counts.append(f"{len(group)} serious issue{plural}")
        elif severity == Severity.WARNING:
            counts.append(f"{len(group)} warning{plural}")
        else:
            counts.append(f"{len(group)} info")
    return ", ".join(counts)


def detail_text(finding: Finding) -> str:
    """Describe a selected finding: its detail, then the parts it names."""
    sections = [finding.detail] if finding.detail else []
    if finding.references:
        sections.append("Parts: " + ", ".join(finding.references))
    return "\n\n".join(sections) or finding.title

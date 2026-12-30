"""What the check makes of the parts a CPL places, grouped for the user to read.

The CPL records one :class:`CplPlacement` per part it places.  Parts of one number on
one footprint that are placed for the same reason read alike, so everything here
works on them as one group.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import re
from typing import Any, NamedTuple, Optional

from .controller import CheckedPart
from .geometry import named_pads
from .polarity import part_kind
from .verdicts import FAILED, PENDING, StoredVerdict

# How KiCad's libraries and EasyEDA name the footprint of a two-pin connector.
_CONNECTOR = re.compile(r"(^|_)1x0?2(?![0-9])|^(CONN|HDR)-", re.IGNORECASE)


# What a correction rule was matched by, as ``CorrectionMatch.source`` has it.
OWN_RULE = "lcsc"
_MATCHED_BY = {
    OWN_RULE: "the part number",
    "ref": "its reference",
    "val": "its value",
    "fpt": "its footprint",
}


class Rule(NamedTuple):
    """What a correction rule adds to a part: a turn, and an offset in mm."""

    turn: int = 0
    offset: tuple[float, float] = (0.0, 0.0)
    source: str = "fpt"

    @classmethod
    def of(cls, match: Any) -> Optional[Rule]:
        """Return what the ``CorrectionMatch`` of a part does to it, None for no match."""
        if match is None:
            return None
        rule = match.correction
        return cls(rule.rotation, rule.offset, match.source)

    @property
    def matched_by(self) -> str:
        """Say what the rule was matched by."""
        return _MATCHED_BY[self.source]

    @property
    def shift(self) -> str:
        """Say how far the rule moves the part, to follow what it does otherwise."""
        return ", moved {:g}/{:g} mm".format(*self.offset) if any(self.offset) else ""

    @property
    def text(self) -> str:
        """Say what the rule did to the part."""
        done = []
        if self.turn:
            done.append(f"turned it {self.turn}°")
        if any(self.offset):
            done.append("moved it {:g}/{:g} mm".format(*self.offset))
        return " and ".join(done) or "left it as it is"


@dataclass(frozen=True)
class CplPlacement:
    """How the CPL places a part, apart from its reference.

    ``rule`` is the correction rule that matches the part, None for no rule. It
    places the part when the check gives no turn, and is only compared otherwise.
    """

    lcsc: str
    footprint_name: str
    verdict: Optional[StoredVerdict]  # None for a part without an LCSC number
    turn_matters: bool
    at_origin: bool  # at JLC's package origin rather than the middle of the pads
    rule: Optional[Rule]

    @classmethod
    def of(
        cls, checked: CheckedPart, at_origin: bool, rule: Optional[Rule]
    ) -> CplPlacement:
        """Describe how a checked part is placed."""
        return cls(
            checked.part.lcsc,
            checked.part.footprint_name.split(":", 1)[-1],
            checked.verdict,
            turn_matters(checked),
            at_origin,
            rule and rule._replace(turn=rule.turn % 360),
        )

    @property
    def likeness(self) -> tuple[Any, ...]:
        """Return what makes two parts read alike.

        The verdict's measurements are left out: they differ in the last digit
        between equal parts on the board at different angles.
        """
        return (
            self.lcsc,
            self.footprint_name,
            self.turn,
            self.verdict and self.verdict.source,
            self.problem,
            self.caveat,
            self.turn_matters,
            self.at_origin,
            self.rule,
        )

    @property
    def turn(self) -> Optional[int]:
        """Return the turn the check gives the part, None to leave it to the rules."""
        return None if self.verdict is None else self.verdict.emitted_rotation

    @property
    def misfit(self) -> bool:
        """Return whether JLC's footprint is known and is not the board's."""
        verdict = self.verdict
        return (
            verdict is not None
            and verdict.status == "red"
            and verdict.fit not in (None, "no_data")
        )

    @property
    def problem(self) -> str:
        """Say why the check gives no turn, "" for a part judged or set by the user."""
        verdict = self.verdict
        if verdict is None:
            return "no LCSC number to check it by"
        if self.turn is not None:
            return ""
        if verdict.status == PENDING:
            return "JLC's footprint has not arrived"
        if verdict.status == FAILED:
            return "JLC's footprint could not be checked"
        if verdict.status != "red":
            return "the check could not tell its rotation"
        if self.misfit:
            return "it does not fit JLC's footprint"
        return "EasyEDA's data on it contradicts itself"

    @property
    def caveat(self) -> str:
        """Say what will look odd about a part JLC's footprint turned, "" for nothing."""
        verdict = self.verdict
        if verdict is None or verdict.source != "derived":
            return ""
        if verdict.polarity_light == "yellow":
            return "JLC's pin-1 marker will sit on the other terminal"
        if verdict.body_excess_mm is not None:
            return (
                f"JLC's body is {verdict.body_excess_mm:g} mm larger than the courtyard"
            )
        return (
            "it fits JLC's footprint, but not in every way"
            if verdict.status == "yellow"
            else ""
        )

    @property
    def rule_note(self) -> str:
        """Say what the rules would have done to a part the check turned, "" for the same."""
        rule = self.rule or Rule()
        if self.turn is None or rule[:2] == (self.turn % 360, (0, 0)):
            return ""
        return f"your correction rules would have {rule.text}"

    @property
    def fallback(self) -> str:
        """Say what happens to a part the check gives no turn."""
        if self.rule is None:
            return "it keeps KiCad's angle, as no correction rule matches it"
        return f"your correction rule for {self.rule.matched_by} {self.rule.text}"


def turn_matters(checked: CheckedPart) -> bool:
    """Return whether a wrong turn could connect a part wrongly.

    It can with three or more pads (a push button has two for each of its two
    terminals), and with two when they belong to a connector or a polarized part,
    which the footprint's name and pin functions say.  A resistor's two ends are
    alike, and a test point has only one.  A part whose JLC footprint is there and
    still says nothing is not a plain one, whatever it is called.
    """
    verdict = checked.verdict
    pads = named_pads(list(checked.part.pads))
    if len({pad.number for pad in pads}) < 2:
        return False
    if len(pads) > 2:
        return True
    if verdict is not None and verdict.status == "unknown" and verdict.puuid:
        return True
    # A footprint made from EasyEDA's has EasyEDA's name for the package.
    name = checked.part.footprint_name.split(":", 1)[-1]
    return bool(_CONNECTOR.search(name)) or part_kind(name, name, pads, []).polarized


def grouped(
    placements: Iterable[tuple[str, CplPlacement]],
) -> dict[CplPlacement, tuple[str, ...]]:
    """Return the references placed alike, each once, by how the first is placed."""
    groups: dict[tuple[Any, ...], tuple[CplPlacement, dict[str, None]]] = {}
    for reference, placement in placements:
        _first, names = groups.setdefault(placement.likeness, (placement, {}))
        # A panel repeats every reference once per board.
        names[reference] = None
    return {placement: tuple(names) for placement, names in groups.values()}


def some_of(references: Sequence[str]) -> str:
    """Return the references as text, the first six of a long list and how many follow."""
    if len(references) <= 6:
        return ", ".join(references)
    return f"{', '.join(references[:6])} and {len(references) - 6} more"


def summary_lines(groups: Mapping[CplPlacement, tuple[str, ...]]) -> list[str]:
    """Return a line for the log on each group: what the CPL does with it, and why."""
    lines = []
    for placement, references in groups.items():
        verdict = placement.verdict
        if placement.turn is None:
            done = f"{placement.problem}; {placement.fallback}"
        elif verdict is not None and verdict.source == "override":
            done = f"turned {placement.turn}° as you set it"
        else:
            done = f"turned {placement.turn}° to match JLC's footprint"
        if placement.at_origin:
            done += ", at JLC's package origin"
        if placement.rule_note:
            done += f" ({placement.rule_note})"
        lines.append(
            f"{placement.lcsc or '-'} on {placement.footprint_name}: {done}: "
            + ", ".join(references)
        )
    return lines

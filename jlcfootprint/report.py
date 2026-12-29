"""What the check makes of the parts a CPL places, grouped for the user to read.

The CPL records one :class:`CplPlacement` per part it places.  Parts of one number on
one footprint that are placed for the same reason read alike, so everything here
works on them as one group.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import re
from typing import NamedTuple, Optional

from .controller import CheckedPart
from .geometry import named_pads
from .polarity import part_kind
from .verdicts import StoredVerdict

# How KiCad's libraries and EasyEDA name the footprint of a two-pin connector.
_CONNECTOR = re.compile(r"(^|_)1x0?2(?![0-9])|^(CONN|HDR)-", re.IGNORECASE)


class Rule(NamedTuple):
    """What a correction rule adds to a part: a turn, and an offset in mm.

    ``source`` is what matched the part, as ``CorrectionMatch`` has it.
    """

    turn: int = 0
    offset: tuple[float, float] = (0.0, 0.0)
    source: str = "fpt"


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
            checked.part.footprint_name,
            checked.verdict,
            turn_matters(checked),
            at_origin,
            rule and rule._replace(turn=rule.turn % 360),
        )

    @property
    def turn(self) -> Optional[int]:
        """Return the turn the check gives the part, None to leave it to the rules."""
        return None if self.verdict is None else self.verdict.emitted_rotation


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
    """Return the references placed alike, each once, by how they are placed."""
    groups: dict[CplPlacement, dict[str, None]] = {}
    for reference, placement in placements:
        # A panel repeats every reference once per board.
        groups.setdefault(placement, {})[reference] = None
    return {placement: tuple(names) for placement, names in groups.items()}

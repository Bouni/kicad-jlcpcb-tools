"""What the parts list shows of a part's check: a sign, and the text that explains it."""

from __future__ import annotations

from dataclasses import replace
from typing import NamedTuple

from .report import OWN_RULE, CplPlacement, Rule
from .verdicts import FAILED, PENDING, StoredVerdict


class Sign(NamedTuple):
    """A part's cell in the list's JLC column, with its hover text.

    ``rank`` sorts the column, the parts that need a look first.  ``tone`` names the
    colour: ``bad``, ``warning``, ``muted``, ``good`` or ``chosen``.
    """

    rank: int
    glyph: str
    tone: str
    help: str = ""


WRONG = Sign(0, "✗", "bad")
CAUTION = Sign(1, "!", "warning")
UNKNOWN = Sign(2, "?", "muted")
NO_DATA = Sign(3, "‖", "muted")
WAITING = Sign(4, "◷", "muted")
GOOD = Sign(5, "✓", "good")
OVERRIDE = Sign(6, "✓", "chosen")
BLANK = Sign(7, "", "")

ASK_AGAIN = "'Re-fetch data' in the right-click menu asks EasyEDA again."


def sign_of(
    placement: CplPlacement, package: str = "", rules_known: bool = True
) -> Sign:
    """Return the sign of a part placed like this, and why it has it.

    ``package`` is the name of JLC's footprint, "" while it is not known.  Without
    ``rules_known`` the correction rules can't be read, and nothing is said of them.
    """
    verdict = placement.verdict
    if verdict is None:
        return BLANK
    lines = explanation(placement, rules_known)
    if package:
        lines.append(f"JLC's footprint: {package}\nYours: {placement.footprint_name}")
    return _state(placement, verdict)._replace(help="\n".join(lines))


def _state(placement: CplPlacement, verdict: StoredVerdict) -> Sign:
    if verdict.source == "override":
        return OVERRIDE
    if placement.turn is not None:
        return CAUTION if placement.caveat or _breaks_own_rule(placement) else GOOD
    if verdict.status == PENDING:
        return WAITING
    if verdict.status == FAILED:
        return NO_DATA
    return WRONG if verdict.status == "red" else UNKNOWN


def _breaks_own_rule(placement: CplPlacement) -> bool:
    """Return whether the check places a part unlike the rule for its part number.

    That rule was made for this very part, so one of the two is wrong.  A rule for a
    footprint, a value or a reference covers parts that JLC draws differently.
    """
    rule = placement.rule
    return rule is not None and rule.source == OWN_RULE and placement.rule_note != ""


def explanation(placement: CplPlacement, rules_known: bool = True) -> list[str]:
    """Say in a few sentences how a part with an LCSC number is placed, and why."""
    verdict = placement.verdict
    if verdict is None:
        return []
    if verdict.source == "override":
        return _override(placement, verdict)
    if placement.turn is not None:
        lines = [f"Turned {placement.turn}° to match JLC's footprint."]
        if placement.caveat:
            lines.append(sentence(verdict.notes or placement.caveat))
        return lines + _unapplied_rule(placement)
    lines = [_why_not(placement, verdict)]
    if not rules_known:
        lines.append("Your correction rules can't be read.")
    elif placement.rule is None:
        lines.append("It keeps KiCad's angle, as no correction rule matches it.")
    else:
        lines.append(
            f"Your correction rule for {placement.rule.matched_by} places it: "
            f"{_rule(placement.rule)}."
        )
    if verdict.status == FAILED:
        lines.append(ASK_AGAIN)
    return lines


def _override(placement: CplPlacement, verdict: StoredVerdict) -> list[str]:
    """Explain a part the user turned, and what the check says of it on its own."""
    lines = [f"Turned {placement.turn}° as you set it."]
    if verdict.override_note:
        lines.append(f"Your note: {verdict.override_note}")
    unset = replace(verdict, override_rotation=None)
    alone = replace(placement, verdict=unset)
    if alone.turn is None:
        lines.append(_why_not(alone, unset))
    elif alone.turn == placement.turn:
        lines.append("JLC's footprint gives the same turn.")
    else:
        lines.append(f"JLC's footprint gives {alone.turn}°.")
    return lines + _unapplied_rule(placement)


def _unapplied_rule(placement: CplPlacement) -> list[str]:
    """Name the rule that would place a turned part otherwise."""
    rule = placement.rule
    if rule is None or not placement.rule_note:
        return []
    return [
        f"Your correction rule for {rule.matched_by} says {_rule(rule)}. "
        "It is not applied."
    ]


def _why_not(placement: CplPlacement, verdict: StoredVerdict) -> str:
    """Say why the check gives a part no turn."""
    if verdict.status == FAILED and verdict.notes:
        return sentence(f"{placement.problem}: {verdict.notes}")
    return sentence(verdict.notes or placement.problem)


def _rule(rule: Rule) -> str:
    """Return what a correction rule does to a part, as the user entered it."""
    return f"{rule.turn}°{rule.shift}"


def sentence(text: str) -> str:
    """Return a note as a sentence."""
    text = text.strip()
    return text[:1].upper() + text[1:] + ("" if text.endswith(".") else ".")

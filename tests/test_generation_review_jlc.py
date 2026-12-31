"""What the footprint check found of the placed parts, as findings for the review pane."""

from collections.abc import Iterator
from types import ModuleType
from typing import Any, Optional

import pytest

from jlcfootprint.report import CplPlacement, Rule
from jlcfootprint.verdicts import FAILED, PENDING, StoredVerdict

from .wx_harness import load_siblings


@pytest.fixture
def review() -> Iterator[ModuleType]:
    """Load the real findings module as a plugin sibling."""
    with load_siblings("generation_review_tests", ("generation_review",), {}) as loaded:
        yield loaded["generation_review"]


def verdict(status: str, **facts: Any) -> StoredVerdict:
    """Return a verdict on part C1."""
    return StoredVerdict("C1", "h", status=status, **facts)


def placed(
    of: Optional[StoredVerdict],
    *,
    matters: bool = True,
    rule: Optional[Rule] = None,
) -> CplPlacement:
    """Return how the CPL places a part with this verdict."""
    return CplPlacement("C1" if of else "", "SOT-23", of, matters, False, rule)


UNKNOWN = verdict("unknown", fit="no_data", notes="no JLC footprint data")
TURNS = Rule(180)
OWN = Rule(180, source="lcsc")
KEPT = "it keeps KiCad's angle, as no correction rule matches it"
TURNED = "your correction rule for its footprint turned it 180°"
SETTLED = "your correction rule for the part number turned it 180°"


@pytest.mark.parametrize(
    ("placement", "severity", "title"),
    [
        (
            placed(verdict(PENDING), matters=False),
            "ERROR",
            f"JLC's footprint has not arrived; {KEPT}",
        ),
        (
            placed(verdict(FAILED), matters=False, rule=TURNS),
            "ERROR",
            f"JLC's footprint could not be checked; {TURNED}",
        ),
        (
            placed(verdict(FAILED), rule=OWN),
            "INFO",
            f"JLC's footprint could not be checked; {SETTLED}",
        ),
        (
            placed(verdict("red", fit="count"), matters=False, rule=OWN),
            "ERROR",
            f"it does not fit JLC's footprint; {SETTLED}",
        ),
        (
            placed(verdict("red", fit="no_data"), matters=False, rule=TURNS),
            "ERROR",
            f"EasyEDA's data on it contradicts itself; {TURNED}",
        ),
        (
            placed(verdict("red", fit="no_data"), rule=OWN),
            "INFO",
            f"EasyEDA's data on it contradicts itself; {SETTLED}",
        ),
        (placed(UNKNOWN), "WARNING", f"the check could not tell its rotation; {KEPT}"),
        (
            placed(UNKNOWN, rule=TURNS),
            "WARNING",
            f"the check could not tell its rotation; {TURNED}",
        ),
        (
            placed(UNKNOWN, rule=OWN),
            "INFO",
            f"the check could not tell its rotation; {SETTLED}",
        ),
        (
            placed(UNKNOWN, matters=False, rule=TURNS),
            "INFO",
            f"the check could not tell its rotation; {TURNED}",
        ),
        (
            placed(verdict("yellow", rotation=90, polarity_light="yellow")),
            "INFO",
            "JLC's pin-1 marker will sit on the other terminal",
        ),
    ],
)
def test_a_group_is_as_serious_as_what_a_wrong_angle_could_cost(
    review: ModuleType, placement: CplPlacement, severity: str, title: str
) -> None:
    """Each group gives one finding, which names its parts first."""
    (finding,) = review.jlc_placement_findings({placement: ("Q1", "Q2")})
    assert finding.severity == review.Severity[severity]
    assert finding.check == "JLC footprints"
    assert finding.title == f"Q1, Q2: {title}"
    assert finding.references == ("Q1", "Q2")


@pytest.mark.parametrize(
    "placement",
    [
        placed(verdict("green", rotation=90), rule=TURNS),
        placed(verdict("red", override_rotation=0), rule=TURNS),
        placed(verdict(PENDING, override_rotation=90)),
        placed(None),
        placed(None, rule=TURNS),
    ],
    ids=[
        "judged",
        "set by the user",
        "set and not judged",
        "no number",
        "no number and a rule",
    ],
)
def test_a_part_with_nothing_to_decide_is_not_reported(
    review: ModuleType, placement: CplPlacement
) -> None:
    """The log lists it; a part without a number is not placed by JLC at all."""
    assert review.jlc_placement_findings({placement: ("Q1",)}) == []


def test_a_title_names_only_the_first_of_many_parts(review: ModuleType) -> None:
    """A row is one line, and what is wrong has to be on it."""

    def title(count: int) -> str:
        names = tuple(f"R{number}" for number in range(1, count + 1))
        (finding,) = review.jlc_placement_findings({placed(UNKNOWN): names})
        assert finding.references == names
        return finding.title.partition(":")[0]

    assert title(4) == "R1, R2, R3, R4"
    assert title(5) == "R1, R2, R3 and 2 more"


_PREVIEW = "Check these parts in JLC's placement preview before ordering."
_NO_PREVIEW = "JLC's placement preview may have no drawing to check the angle by."
_SAVE = (
    " Once you know the right angle, 'Add Correction by LCSC' in the parts list saves "
    "it for the part number."
)


@pytest.mark.parametrize(
    ("of", "rule", "done", "advice"),
    [
        (UNKNOWN, None, KEPT, _NO_PREVIEW + _SAVE),
        (UNKNOWN, OWN, SETTLED, _NO_PREVIEW),
        (
            verdict("unknown", puuid="f", notes="no JLC footprint data"),
            TURNS,
            TURNED,
            _PREVIEW + _SAVE,
        ),
        (
            verdict("red", fit="count", notes="no JLC footprint data"),
            OWN,
            SETTLED,
            _PREVIEW,
        ),
        (
            verdict("red", fit="count", notes="no JLC footprint data"),
            TURNS,
            TURNED,
            _PREVIEW + _SAVE[:-1] + ", but these parts stay listed here.",
        ),
    ],
)
def test_the_detail_says_what_was_done_and_how_to_check_it(
    review: ModuleType,
    of: StoredVerdict,
    rule: Optional[Rule],
    done: str,
    advice: str,
) -> None:
    """The preview shows no part JLC has no drawing of, and an own rule is saved already."""
    (finding,) = review.jlc_placement_findings({placed(of, rule=rule): ("Q1",)})
    done = done[0].upper() + done[1:]
    assert finding.detail == f"C1 on SOT-23: no JLC footprint data. {done}.\n\n{advice}"


@pytest.mark.parametrize(
    ("missing", "why"),
    [
        (verdict(FAILED, notes="HTTP 500."), "HTTP 500"),
        (verdict(PENDING), "JLC's footprint has not arrived"),
    ],
)
def test_a_part_that_was_not_fetched_can_be_asked_for_again(
    review: ModuleType, missing: StoredVerdict, why: str
) -> None:
    """The detail says why there is no footprint and that generating again retries."""
    (finding,) = review.jlc_placement_findings({placed(missing): ("Q1",)})
    assert finding.detail == (
        f"C1 on SOT-23: {why}. It keeps KiCad's angle, as no correction rule "
        "matches it.\n\n"
        "Cancel and generate again to ask EasyEDA for what's missing."
    )

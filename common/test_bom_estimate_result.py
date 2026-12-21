"""Coherent BOM calculations shared by ordinary and variant presentation."""

from typing import Any, Optional
from unittest.mock import Mock

import pytest

from bom_estimation.view import evaluate_bom_estimate

EXPECTED_DISPLAYS = {
    "economic": (False, None, "Estimated pricing mode: Economic"),
    "standard": (True, "Why Standard…", "Estimated pricing mode: Standard"),
    "conflict": (
        True,
        "Review conflict…",
        "Mode conflict · 1 selected part is Economic Only",
    ),
    "unknown": (
        None,
        "Review parts…",
        "Assembly mode unknown · 1 part classification missing",
    ),
    "absent": (None, None, "Assembly mode: N/A"),
}


def _part(reference: str, lcsc: str = "C1", **values: Any) -> dict[str, Any]:
    """Represent a BOM assignment with explicit per-test flag overrides."""
    return {"reference": reference, "lcsc": lcsc, "exclude_from_bom": 0, **values}


def test_price_values_preserve_fractional_precision_and_quantity_tiers() -> None:
    """Deduplicated prices retain zero and joint tiers; only display labels round."""
    parts = [_part("R1"), _part("R2"), _part("R3", "C2"), _part("R4", "C3")]
    catalog = {
        "C1": {"price": "1-9:0.012341,10-:0.0012341"},
        "C2": {"price": "1-:0.0012342"},
        "C3": {"price": "1-:0"},
    }
    details = Mock(side_effect=catalog.__getitem__)
    result = evaluate_bom_estimate(parts, 5, details, sides={})
    prices, labels = result.prices, result.price_labels

    assert prices == {
        "R1": 0.0012341 * 5,
        "R2": 0.0012341 * 5,
        "R3": 0.0012342 * 5,
        "R4": 0.0,
    }
    assert prices["R4"] < prices["R1"] < prices["R3"]
    assert labels == {
        "R1": "$0.0062",
        "R2": "$0.0062",
        "R3": "$0.0062",
        "R4": "$0.0000",
    }
    assert [call.args[0] for call in details.call_args_list] == ["C1", "C2", "C3"]


def test_dnp_rows_no_longer_set_the_price_tier() -> None:
    """DNP rows are priced at the code's order tier; they never lower it."""
    parts = [
        _part("R1"),
        _part("R2", assembly_flags='{"is_dnp": true}'),
        _part("R3", exclude_from_bom=1),
        _part("R4", ""),
    ]

    def details(_lcsc: str) -> dict[str, str]:
        return {"price": "1-9:1,10-14:0.5,15-:0.1"}

    result = evaluate_bom_estimate(iter(parts), 5, details, sides={})
    prices, labels = result.prices, result.price_labels

    assert prices == {"R1": 5.0, "R2": 5.0, "R3": None, "R4": None}
    assert labels == {"R1": "$5.0000", "R2": "$5.0000", "R3": "", "R4": ""}


def test_dnp_row_is_priced_at_the_order_tier_not_its_own() -> None:
    """With billable rows on the code, a DNP row takes the order's unit price."""
    parts = [
        _part("R1"),
        _part("R2"),
        _part("R3", assembly_flags='{"is_dnp": true}'),
    ]
    result = evaluate_bom_estimate(
        parts,
        5,
        lambda _lcsc: {"price": "1-9:1,10-14:0.5,15-:0.1"},
        sides={},
    )
    assert result.price_labels["R3"] == "$2.5000"
    assert result.price_labels["R1"] == "$2.5000"


def test_dnp_rows_of_an_unbilled_code_use_their_own_tier() -> None:
    """A code with only DNP rows is priced at the tier for those rows."""
    parts = [
        _part("R1", assembly_flags='{"is_dnp": true}'),
        _part("R2", assembly_flags='{"is_dnp": true}'),
    ]
    result = evaluate_bom_estimate(
        parts, 5, lambda _lcsc: {"price": "1-9:1,10-:0.5"}, sides={}
    )
    assert result.prices == {"R1": 2.5, "R2": 2.5}
    assert result.order_notes == {}


def test_a_reference_with_a_superscript_digit_still_gets_its_order_note() -> None:
    """Sorting shared references tolerates digits int() cannot read."""
    parts = [
        _part("R1\u00b2", least_number=20, loss_number=0),
        _part("R2", least_number=20, loss_number=0),
    ]
    result = evaluate_bom_estimate(
        parts, 2, lambda _lcsc: {"price": "1-:0.01"}, sides={}
    )
    assert result.order_notes["R2"].endswith("shared by R1\u00b2, R2")


def test_dnp_row_has_no_order_note() -> None:
    """Only billable rows carry the hover note."""
    parts = [
        _part("R1", least_number=1, loss_number=0),
        _part("R2", least_number=1, loss_number=0, assembly_flags='{"is_dnp": true}'),
    ]
    result = evaluate_bom_estimate(
        parts, 1, lambda _lcsc: {"price": "1-:0.01"}, sides={"R1": {"top"}}
    )
    assert set(result.order_notes) == {"R1"}


def test_labels_cover_a_billable_row_without_a_reference() -> None:
    """Reference-less billable rows count toward the order and its tier."""
    parts = [
        _part("R1", least_number=1, loss_number=0),
        _part("R2", least_number=1, loss_number=0),
        {"lcsc": "C1", "exclude_from_bom": 0, "least_number": 1, "loss_number": 0},
    ]
    result = evaluate_bom_estimate(
        parts, 2, lambda _lcsc: {"price": "1-:0.01"}, sides={"R1": {"top"}}
    )
    assert result.summary is not None
    assert result.summary.component_cost == pytest.approx(0.06)
    assert result.prices["R1"] == pytest.approx(0.03)
    assert result.prices["R2"] == pytest.approx(0.03)
    assert result.order_notes["R1"].startswith("JLC order for C1: 6 pcs (6 needed;")


def test_order_note_lists_references_in_natural_order_without_duplicates() -> None:
    """R2 sorts before R10, and a repeated reference is named once."""
    parts = [
        _part("R10", least_number=1, loss_number=0),
        _part("R2", least_number=1, loss_number=0),
        _part("R2", least_number=1, loss_number=0),
    ]
    result = evaluate_bom_estimate(
        parts, 1, lambda _lcsc: {"price": "1-:0.01"}, sides={}
    )
    assert result.order_notes["R10"].endswith("shared by R2, R10")


def test_billable_labels_share_the_code_cost() -> None:
    """A code's billable referenced rows split its order cost between them."""
    parts = [
        _part("R1", least_number=20, loss_number=10),
        _part("R2", least_number=20, loss_number=10),
        {"lcsc": "C1", "exclude_from_bom": 0, "least_number": 20, "loss_number": 10},
    ]

    def details(_lcsc: str) -> dict[str, str]:
        return {"price": "1-:0.01"}

    result = evaluate_bom_estimate(
        parts, 2, details, sides={"R1": {"top"}, "R2": {"top"}}
    )

    assert result.prices["R1"] == pytest.approx(0.10)
    assert result.prices["R2"] == pytest.approx(0.10)
    assert result.summary is not None
    assert result.summary.component_cost == pytest.approx(0.20)
    assert result.prices["R1"] + result.prices["R2"] == pytest.approx(
        result.summary.component_cost
    )


def test_order_note_states_the_order() -> None:
    """The hover line names the order JLC will charge, only when rules are known."""

    def details(_lcsc: str) -> dict[str, str]:
        return {"price": "1-:0.01"}

    shared = evaluate_bom_estimate(
        [
            _part("R3", "C25804", least_number=20, loss_number=10),
            _part("R7", "C25804", least_number=20, loss_number=10),
        ],
        1,
        details,
        sides={"R3": {"top"}, "R7": {"bottom"}},
    )
    expected = (
        "JLC order for C25804: 22 pcs "
        "(2 needed + 10 attrition × 2 sides; minimum 20), shared by R3, R7"
    )
    assert shared.order_notes == {"R3": expected, "R7": expected}
    assert shared.summary is not None
    assert shared.summary.component_cost == pytest.approx(0.22)
    assert shared.prices["R3"] + shared.prices["R7"] == pytest.approx(0.22)

    plain = evaluate_bom_estimate(
        [_part("R1", "C1", least_number=1, loss_number=0)],
        2,
        details,
        sides={"R1": {"top"}},
    )
    assert plain.order_notes == {
        "R1": "JLC order for C1: 2 pcs (2 needed; no minimum or attrition)"
    }

    unknown = evaluate_bom_estimate([_part("R1", "C1")], 2, details, sides={})
    assert unknown.order_notes == {}


def test_order_note_shortens_a_long_reference_list_and_singular_side() -> None:
    """Six references are named, then a count; one side reads singular."""
    parts = [_part(f"R{n}", "C9", least_number=1, loss_number=2) for n in range(1, 10)]
    sides = {f"R{n}": {"top"} for n in range(1, 10)}
    result = evaluate_bom_estimate(
        parts, 1, lambda _lcsc: {"price": "1-:0.01"}, sides=sides
    )
    assert result.order_notes["R9"] == (
        "JLC order for C9: 11 pcs (9 needed + 2 attrition × 1 side), "
        "shared by R1, R2, R3, R4, R5, R6, and 3 more"
    )


@pytest.mark.parametrize(
    "encoded", ["", "invalid", "1:-1", "1-:-1", "1-:nan", "1-:inf", "1-:-inf"]
)
def test_invalid_prices_are_missing_from_comparison_and_totals(
    encoded: str,
) -> None:
    """Invalid catalog prices appear as unavailable in the complete estimate."""
    result = evaluate_bom_estimate(
        [_part("R1")], 5, lambda _lcsc: {"price": encoded}, sides={}
    )

    assert result.prices == {"R1": None}
    assert result.price_labels == {"R1": "N/A"}
    assert result.summary is not None
    assert result.summary.component_cost == 0
    assert result.summary.missing_prices == 1


@pytest.mark.parametrize(
    ("classification", "count", "sides", "forced", "expected"),
    [
        (0, 5, {"R1": {"top"}}, False, "economic"),
        (2, 5, {"R1": {"top"}}, False, "standard"),
        (0, 5, {"R1": {"top"}}, True, "standard"),
        (0, 5, {"R1": {"top"}, "R2": {"bottom"}}, False, "standard"),
        (1, 51, {"R1": {"top"}}, False, "conflict"),
        (None, 8, {"R1": {"top"}}, False, "unknown"),
        (0, 5, {}, True, "absent"),
    ],
    ids=(
        "economic",
        "standard-part",
        "forced",
        "two-sides",
        "conflict",
        "unknown",
        "absent",
    ),
)
def test_estimate_result_keeps_decision_prices_and_presentation_consistent(
    classification: Any,
    count: int,
    sides: dict[str, set[str]],
    forced: bool,
    expected: str,
) -> None:
    """Ordinary and variant consumers receive the same policy and display result."""
    rows = [
        _part(reference, component_product_type=classification)
        for reference in sides or ["R1"]
    ]
    result = evaluate_bom_estimate(
        rows,
        count,
        lambda _: {"price": "1-:0.20", "type": "Basic"},
        sides=sides,
        force_standard=forced,
    )

    mode, button, status = EXPECTED_DISPLAYS[expected]
    assert result.decision.board_standard is mode
    assert result.details_button_label == button
    assert status in result.summary_text
    assert result.decision.standard_only_refs == (
        set(sides) if classification == 2 else set()
    )
    assert result.prices == {row["reference"]: 0.2 * count for row in rows}
    assert result.price_labels == {
        ref: f"${price:.4f}" for ref, price in result.prices.items()
    }
    assert result.summary.component_cost == 0.2 * count * len(rows)
    if classification is None or result.decision.economic_only_conflict_refs:
        assert "Mode-dependent assembly estimate unavailable" in result.summary_text
        assert "Total $" not in result.summary_text
        assert "Direct BOM Cost:" in result.summary_text


@pytest.mark.parametrize(
    "rows", [[], [_part("R1", "")], [_part("R1", exclude_from_bom=1)]]
)
def test_empty_estimate_result_has_no_prices_or_assembly_details(
    rows: list[dict],
) -> None:
    """Empty estimates need neither native placement nor supplier information."""

    def unexpected_details(_: str) -> dict:
        raise AssertionError("An empty BOM must not query catalog data")

    result = evaluate_bom_estimate(
        rows, 5, unexpected_details, sides={}, force_standard=True
    )

    assert result.summary is None
    assert result.prices == result.price_labels == {}
    assert result.decision.board_standard is None
    assert result.decision.manual_enabled
    assert result.details_button_label is None
    assert result.summary_text == "BOM Estimate (5 boards): " + (
        "no assigned BOM parts" if rows else "no parts"
    )


def _rules_parts(
    count: int, code: str = "C1", first: int = 1, **values: Any
) -> list[dict[str, Any]]:
    return [_part(f"R{n}", code, **values) for n in range(first, first + count)]


def test_added_cost_ignores_a_shared_minimum_that_a_share_splits() -> None:
    """Variant A: R1 carries a tenth of a 100-piece minimum but adds nothing."""
    details = {"C1": {"price": "1-:0.01"}}
    parts = _rules_parts(10, least_number=100, loss_number=0)
    result = evaluate_bom_estimate(
        parts, 5, details.__getitem__, sides={}, with_added_costs=True
    )

    assert result.added_costs["R1"] == pytest.approx(0.0)
    assert result.prices["R1"] == pytest.approx(0.10)


def test_added_cost_when_a_row_moves_to_a_code_without_a_minimum() -> None:
    """Variant B: R1 on C2 adds its own 5 pieces while C1 keeps its minimum."""
    details = {"C1": {"price": "1-:0.01"}, "C2": {"price": "1-:0.01"}}
    parts = [
        _part("R1", "C2", least_number=1, loss_number=0),
        *_rules_parts(9, first=2, least_number=100, loss_number=0),
    ]
    result = evaluate_bom_estimate(
        parts, 5, details.__getitem__, sides={}, with_added_costs=True
    )

    assert result.added_costs["R1"] == pytest.approx(0.05)
    assert result.summary is not None
    assert result.summary.component_cost == pytest.approx(1.05)


def test_added_cost_includes_the_attrition_the_row_brings() -> None:
    """Removing one of three rows drops the order from 16 to 14 pieces."""
    details = {"C1": {"price": "1-:1"}}
    parts = _rules_parts(3, least_number=1, loss_number=10)
    sides = {part["reference"]: {"top"} for part in parts}
    result = evaluate_bom_estimate(
        parts, 2, details.__getitem__, sides=sides, with_added_costs=True
    )

    assert result.added_costs["R1"] == pytest.approx(2.0)


def test_added_cost_can_be_zero_when_removal_moves_the_rest_to_a_dearer_break() -> None:
    """With rules unknown, 10 pieces cost $5.00 and so do the 5 left without R1."""
    details = {"C1": {"price": "1-9:1,10-:0.5"}}
    result = evaluate_bom_estimate(
        _rules_parts(2), 5, details.__getitem__, sides={}, with_added_costs=True
    )

    assert result.added_costs["R1"] == pytest.approx(0.0)


def test_added_cost_for_dnp_excluded_unpriced_and_lone_rows() -> None:
    """DNP adds nothing, excluded and unpriced rows are blank, a lone row adds its cost."""
    details = {"C1": {"price": "1-:0.5"}, "C2": {"price": ""}, "C3": {"price": "1-:2"}}
    parts = [
        _part("R1", "C1"),
        _part("R2", "C1", assembly_flags='{"is_dnp": true}'),
        _part("R3", "C1", exclude_from_bom=1),
        _part("R4", "C2"),
        _part("R5", "C3"),
    ]
    result = evaluate_bom_estimate(
        parts, 3, details.__getitem__, sides={}, with_added_costs=True
    )

    assert result.added_costs["R2"] == 0.0
    assert result.added_costs["R3"] is None
    assert result.added_costs["R4"] is None
    assert result.added_costs["R5"] == pytest.approx(result.prices["R5"])
    assert result.added_costs["R1"] == pytest.approx(result.prices["R1"])


def test_added_cost_never_goes_below_zero() -> None:
    """Without R1 the 8 pieces left cost $8.00 against $6.00 for all 12; R1 adds $0."""
    details = {"C1": {"price": "1-9:1,10-:0.5"}}
    result = evaluate_bom_estimate(
        _rules_parts(3), 4, details.__getitem__, sides={}, with_added_costs=True
    )

    assert result.added_costs == {"R1": 0.0, "R2": 0.0, "R3": 0.0}


def test_equal_added_costs_compare_equal() -> None:
    """R5 adds the same on a five-row code as on a two-row one, to the last digit."""
    details = {"C10": {"price": "1-:0.0011"}, "C22": {"price": "1-:0.0011"}}
    rules = {"least_number": 1, "loss_number": 5}

    def added(rows: list[dict[str, Any]]) -> Optional[float]:
        sides = {row["reference"]: {"top"} for row in rows}
        result = evaluate_bom_estimate(
            rows, 5, details.__getitem__, sides=sides, with_added_costs=True
        )
        return result.added_costs["R5"]

    shared = _rules_parts(5, "C10", **rules)
    moved = [
        *_rules_parts(4, "C10", **rules),
        *_rules_parts(2, "C22", first=5, **rules),
    ]
    assert added(shared) == added(moved) == 0.0055


def test_the_ordinary_window_skips_added_costs() -> None:
    """Only the variant matrix asks for added costs."""
    details = {"C1": {"price": "1-:0.01"}}
    result = evaluate_bom_estimate(_rules_parts(2), 5, details.__getitem__, sides={})

    assert result.added_costs == {}

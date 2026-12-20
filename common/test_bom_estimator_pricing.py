"""Tests for BOM estimator pricing/core logic."""

import pytest

from bom_estimation.pricing import (  # pylint: disable=import-error
    DEFAULT_PRICING,
    AssemblyPricing,
    _collect_billable_bom_parts,
    _PricingRunContext,
    _scan_assembly_state,
    build_lcsc_orders,
    calculate_bom_estimate,
    get_assembly_flags,
    get_unit_price,
    is_tht_part,
    order_costs_without_each_reference,
)
from bom_estimation.view import (
    format_bom_estimate_summary,  # pylint: disable=import-error
)


def _part(lcsc="C1", **overrides):
    """Return a populated SMT BOM row with optional scenario-specific fields."""
    part = {
        "lcsc": lcsc,
        "exclude_from_bom": 0,
        "exclude_from_pos": 0,
        "pad_count": 1,
        "has_tht": 0,
        "assembly_flags": '{"exclude_from_pos": false, "is_dnp": false}',
    }
    part.update(overrides)
    return part


def _estimate(parts, board_count=5, price="1-:0.10", part_type="Basic", **options):
    """Estimate a scenario with a uniform component detail response."""
    return calculate_bom_estimate(
        parts,
        board_count,
        lambda _lcsc: {"price": price, "type": part_type},
        **options,
    )


def test_get_unit_price_quantity_tiers():
    """Tier parser picks expected unit prices."""
    assert get_unit_price(1, "1-9:0.12,10-99:0.08,100-:0.05") == 0.12
    assert get_unit_price(10, "1-9:0.12,10-99:0.08,100-:0.05") == 0.08
    assert get_unit_price(250, "1-9:0.12,10-99:0.08,100-:0.05") == 0.05


def test_get_unit_price_band_boundaries_are_closed_on_both_ends():
    """Tier bounds are inclusive on both ends; bands are non-overlapping.

    JLC's qFrom/qTo brackets are inclusive: a `1-9` band covers q in [1, 9]
    and the next bracket starts at q=10. The previous half-open implementation
    returned -1.0 at every band's upper boundary (q=9, q=99).
    """
    bands = "1-9:0.12,10-99:0.08,100-999:0.05,1000-:0.02"

    # Band 1-9 (closed both ends): just below lower clamps to first band,
    # then 1, 9, just-over (10) crosses into next band.
    assert get_unit_price(0, bands) == 0.12  # below first lower → first price
    assert get_unit_price(1, bands) == 0.12  # exact lower
    assert get_unit_price(9, bands) == 0.12  # exact upper (was the off-by-one)
    assert get_unit_price(10, bands) == 0.08  # exact next lower

    # Band 10-99: lower, just-over, just-under upper, exact upper
    assert get_unit_price(11, bands) == 0.08  # just over lower
    assert get_unit_price(98, bands) == 0.08  # just under upper
    assert get_unit_price(99, bands) == 0.08  # exact upper
    assert get_unit_price(100, bands) == 0.05  # exact next lower

    # Band 100-999: middle band, both boundaries inclusive
    assert get_unit_price(100, bands) == 0.05
    assert get_unit_price(500, bands) == 0.05
    assert get_unit_price(999, bands) == 0.05  # exact upper
    assert get_unit_price(1000, bands) == 0.02  # exact next lower

    # Open-ended last band
    assert get_unit_price(1000, bands) == 0.02
    assert get_unit_price(99999, bands) == 0.02


def test_get_unit_price_drops_malformed_tokens_and_resolves_valid_bands():
    """Garbage tokens are dropped silently and valid bands still resolve."""
    # Mix of valid and malformed tokens; valid bands should still produce
    # the right price.
    mixed = "junk,1-9:0.50,no-colon,abc-9:0.10,10-99:0.30,100-:bad,200-:0.05"
    assert get_unit_price(1, mixed) == 0.50
    assert get_unit_price(9, mixed) == 0.50
    assert get_unit_price(10, mixed) == 0.30
    assert get_unit_price(99, mixed) == 0.30
    # 200- is the only valid open-ended band; "100-:bad" was dropped.
    assert get_unit_price(500, mixed) == 0.05


def test_get_unit_price_returns_negative_one_for_fully_malformed_string():
    """Wholly malformed input returns the -1.0 sentinel."""
    assert get_unit_price(5, "garbage,nope,also-bad") == -1.0
    assert get_unit_price(5, "") == -1.0
    assert get_unit_price(5, "1-9") == -1.0  # no colon
    assert get_unit_price(5, "abc-def:0.10") == -1.0  # non-int range


def test_invalid_prices_do_not_hide_valid_tiers():
    """Keep valid catalog prices, including zero, when other tiers are invalid."""
    bands = "1:-1,1-9:0,10-19:nan,20-29:-1,30-39:inf,40-:0.05"
    assert get_unit_price(1, bands) == 0
    assert get_unit_price(10, bands) == -1.0
    assert get_unit_price(40, bands) == 0.05


@pytest.mark.parametrize("price", ["-1", "nan", "inf"])
def test_invalid_first_tier_does_not_use_next_tier_price(price):
    """Keep the missing-price result for quantities in the first tier."""
    bands = f"1-9:{price},10-:0.05"
    assert get_unit_price(5, bands) == -1.0
    assert get_unit_price(10, bands) == 0.05


def test_calculate_bom_estimate_smt_and_extended_once_per_lcsc():
    """Economic mode charges extended surcharge once per distinct LCSC."""
    parts = [_part("C123"), _part("C123")]

    summary = _estimate(parts, price="1-9:0.30,10-:0.20", part_type="Extended")

    p = DEFAULT_PRICING
    expected_assembly = (
        p.economic_setup_fee
        + p.economic_stencil_fee
        + p.extended_part_fee
        + 10 * p.smt_per_joint_fee
    )
    assert summary.component_cost == pytest.approx(2.000, abs=1e-3)
    assert summary.assembly_cost == pytest.approx(expected_assembly, abs=1e-3)


def test_calculate_bom_estimate_tht_setup_and_no_extended_surcharge_for_tht():
    """THT setup/joint fees apply and SMT extended surcharge is skipped for THT."""
    parts = [_part("C777", pad_count=2, has_tht=1, assembly_process="Wave soldering")]

    summary = _estimate(parts, price="1-:0.50", part_type="Extended")

    p = DEFAULT_PRICING
    expected_assembly = (
        p.economic_setup_fee + p.tht_setup_fee + 10 * p.tht_per_joint_fee
    )
    assert summary.component_cost == pytest.approx(2.500, abs=1e-3)
    assert summary.assembly_cost == pytest.approx(expected_assembly, abs=1e-3)


def test_standard_mode_does_not_charge_extended_surcharge():
    """Standard mode uses std-parts surcharge and does not apply extended fee."""
    parts = [
        _part("CEXT1", pad_count=2, assembly_process="SMT", component_product_type=2),
        _part("CBAS1", assembly_process="SMT", component_product_type=0),
    ]

    def get_details(lcsc):
        return {"price": "1-:1.00", "type": "Extended" if lcsc == "CEXT1" else "Basic"}

    summary = calculate_bom_estimate(
        parts,
        board_count=1,
        get_part_details=get_details,
        board_standard=True,
        smt_populated_sides=1,
    )

    p = DEFAULT_PRICING
    expected_assembly = (
        p.standard_setup_fee
        + p.standard_stencil_fee
        + 2 * p.standard_part_fee
        + 3 * p.smt_per_joint_fee
    )
    assert round(summary.extended_cost, 3) == 0.000
    assert summary.standard_part_surcharge_cost == pytest.approx(
        2 * p.standard_part_fee, abs=1e-3
    )
    assert summary.assembly_cost == pytest.approx(expected_assembly, abs=1e-3)


def test_get_assembly_flags_handles_bad_json():
    """Malformed JSON in assembly flags falls back to empty dict."""
    assert get_assembly_flags({"assembly_flags": "not-json"}) == {}


def test_is_tht_part_uses_assembly_process_fallback():
    """THT detection falls back to assembly process text when has_tht is missing."""
    assert is_tht_part({"has_tht": None, "assembly_process": "Wave soldering"})
    assert not is_tht_part({"has_tht": None, "assembly_process": "SMT"})


def test_assembly_pricing_custom_instance_overrides_defaults():
    """Custom pricing inputs propagate through total assembly calculation."""
    part = _part(pad_count=2)
    cheap = AssemblyPricing(
        economic_setup_fee=1.0,
        economic_stencil_fee=0.5,
        extended_part_fee=0.0,
        smt_per_joint_fee=0.001,
    )
    summary = _estimate([part], pricing=cheap)
    expected_assembly = 1.0 + 0.5 + 10 * 0.001
    assert summary.assembly_cost == pytest.approx(expected_assembly, abs=1e-4)


def test_collect_billable_bom_parts_filters_excluded_unassigned_and_dnp():
    """Billable filter excludes unassigned, excluded, and DNP rows."""
    parts = [
        _part(reference="R1", assembly_flags="{}"),
        _part("", reference="R2", assembly_flags="{}"),
        _part("C3", reference="R3", exclude_from_bom=1, assembly_flags="{}"),
        _part("C4", reference="R4", assembly_flags='{"is_dnp": true}'),
    ]

    filtered = _collect_billable_bom_parts(parts)
    assert [part["reference"] for part in filtered] == ["R1"]


def test_scan_assembly_state_reports_joints_standard_and_extended_sets():
    """Scan reports joints/surcharges and trusts current POS over stale JSON."""
    bom_parts = [
        _part(
            "C-SMT-STD",
            reference="U1",
            pad_count=2,
            component_product_type=2,
        ),
        _part(
            "C-THT-EXT",
            reference="J1",
            pad_count=3,
            has_tht=1,
            component_product_type=0,
            assembly_flags='{"exclude_from_pos": true}',
        ),
        _part(
            "C-SMT-EXT-NOPOS",
            reference="R9",
            exclude_from_pos=1,
            pad_count=2,
            component_product_type=0,
            assembly_flags='{"exclude_from_pos": false}',
        ),
    ]

    details_map = {
        "C-SMT-STD": {"type": "Basic", "price": "1-:0.10"},
        "C-THT-EXT": {"type": "Extended", "price": "1-:0.20"},
        "C-SMT-EXT-NOPOS": {"type": "Extended", "price": "1-:0.30"},
    }
    scan = _scan_assembly_state(
        bom_parts,
        board_count=5,
        run_context=_PricingRunContext(get_part_details=lambda lcsc: details_map[lcsc]),
    )

    assert scan.standard_present is True
    assert scan.populated_part_present is True
    assert scan.tht_present is True
    assert scan.smt_joints == 10
    assert scan.tht_joints == 15
    assert scan.smt_lcsc == {"C-SMT-STD"}
    assert scan.extended_lcsc == {"C-SMT-EXT-NOPOS"}


@pytest.mark.parametrize(
    ("product_type", "uses_standard"),
    [("2", True), ("bad", False)],
)
def test_pricing_fallback_uses_shared_product_type_classifier(
    product_type, uses_standard
):
    """Representative legacy fallback inputs exercise classifier integration."""
    part = _part(pad_count=2, component_product_type=product_type)

    summary = _estimate(
        [part],
        board_standard=None,
        smt_populated_sides=1,
    )

    assert (summary.standard_setup_cost > 0) is uses_standard
    assert (summary.economic_setup_cost > 0) is (not uses_standard)


@pytest.mark.parametrize("populated", [False, True])
def test_explicit_population_overrides_legacy_flags_for_billable_parts(
    populated: bool,
) -> None:
    """An in-memory native flag takes precedence without serializing another JSON row."""
    part = _part(is_dnp=not populated, assembly_flags='{"is_dnp": true, "custom": 7}')
    flags = get_assembly_flags(part)
    assert flags["is_dnp"] is (not populated)
    assert flags["custom"] == 7
    assert _collect_billable_bom_parts([part]) == ([part] if populated else [])


@pytest.mark.parametrize("serialized", ["not-json", "[]", "null"])
def test_direct_flags_remain_usable_with_unavailable_legacy_flags(
    serialized: str,
) -> None:
    """Missing or malformed persisted flags do not override explicit current inputs."""
    part = {"assembly_flags": serialized, "is_dnp": True, "exclude_from_bom": False}
    assert get_assembly_flags(part) == {"is_dnp": True, "exclude_from_bom": False}


def _ruled(reference="R1", least=20, loss=10, **overrides):
    """Return a placed row that carries JLC's minimum and attrition rules."""
    return _part(reference=reference, least_number=least, loss_number=loss, **overrides)


def _orders(parts, board_count=2, price="1-:0.01", sides=None):
    """Build the per-code orders with a uniform price response."""
    return build_lcsc_orders(
        parts, board_count, lambda _lcsc: {"price": price}, sides=sides
    )


def test_minimum_dominates_a_small_order():
    """A minimum above need plus attrition sets the order size."""
    result = _estimate(
        [_ruled()], board_count=2, price="1-:0.01", sides={"R1": {"top"}}
    )
    assert result.component_cost == pytest.approx(0.20)
    assert result.quantity_overhead_cost == pytest.approx(0.18)


def test_attrition_dominates_when_above_the_minimum():
    """Need plus attrition beats a small minimum."""
    result = _estimate(
        [_ruled(least=5)], board_count=2, price="1-:0.01", sides={"R1": {"top"}}
    )
    assert result.component_cost == pytest.approx(0.12)
    assert result.quantity_overhead_cost == pytest.approx(0.10)


def test_attrition_counts_once_per_side():
    """One code on two sides loses parts on each side."""
    parts = [_ruled("R1"), _ruled("R2")]
    orders = _orders(parts, board_count=1, sides={"R1": {"top"}, "R2": {"bottom"}})
    assert orders["C1"].sides == 2
    assert orders["C1"].order_qty == 22


def test_attrition_is_per_side_not_per_reference():
    """Two references on one side lose parts once, with or without a map."""
    parts = [_ruled("R1", least=5), _ruled("R2", least=5)]
    mapped = _orders(parts, board_count=1, sides={"R1": {"top"}, "R2": {"top"}})
    assert mapped["C1"].sides == 1
    assert mapped["C1"].order_qty == 12
    unmapped = _orders(parts, board_count=1, sides=None)
    assert unmapped["C1"].sides == 1
    assert unmapped["C1"].order_qty == 12


def test_reference_less_row_with_empty_key_does_not_raise():
    """A row without a reference matches only an empty-string key."""
    parts = [_ruled(reference=None, least=5)]
    orders = _orders(parts, board_count=1, sides={"": {"top"}})
    assert orders["C1"].sides == 1
    assert orders["C1"].order_qty == 11


def test_bom_only_reference_adds_no_attrition_even_when_mapped():
    """A position-excluded row is not placed, whatever the side map says."""
    parts = [_ruled(least=5, exclude_from_pos=1)]
    orders = _orders(parts, sides={"R1": {"top"}})
    assert orders["C1"].sides == 0
    assert orders["C1"].order_qty == 5


def test_unknown_side_map_counts_one_side_and_a_missing_reference_none():
    """No map means one side if placed; a map without the reference means none."""
    parts = [_ruled(least=5)]
    assert _orders(parts, sides=None)["C1"].order_qty == 12
    assert _orders(parts, sides={})["C1"].order_qty == 5


def test_unknown_rules_keep_todays_cost():
    """Missing or half-known rules leave the arithmetic as it was."""
    plain = _estimate([_part(), _part()], board_count=3)
    half = _estimate(
        [
            _part(reference="R1", least_number=20, loss_number=None),
            _part(reference="R2"),
        ],
        board_count=3,
        sides={"R1": {"top"}, "R2": {"top"}},
    )
    mirrored = _estimate(
        [
            _part(reference="R1", least_number=None, loss_number=10),
            _part(reference="R2"),
        ],
        board_count=3,
        sides={"R1": {"top"}, "R2": {"top"}},
    )
    keyed = _estimate([_part(reference="R1"), _part(reference="R2")], board_count=3)
    assert half.component_cost == pytest.approx(plain.component_cost)
    assert keyed.component_cost == pytest.approx(plain.component_cost)
    assert mirrored.component_cost == pytest.approx(plain.component_cost)
    assert half.quantity_overhead_cost == 0
    assert mirrored.quantity_overhead_cost == 0
    assert keyed.quantity_overhead_cost == 0
    assert not _orders([_part(least_number=20)])["C1"].rules_known


def test_order_quantity_can_cross_a_price_tier():
    """The price is looked up at the order quantity, not at need."""
    orders = _orders([_ruled(least=1)], price="1-9:1,10-:0.5", sides={"R1": {"top"}})
    order = orders["C1"]
    assert order.order_qty == 12
    assert order.unit_price == 0.5
    assert order.cost == pytest.approx(6.0)
    # Need is 2 at $1.00 = $2.00; the order of 12 at $0.50 = $6.00.
    assert order.need_unit_price == 1.0
    assert order.overhead == pytest.approx(4.0)


def test_a_need_below_every_price_break_falls_back_to_the_order_price():
    """With no break covering need, overhead prices need at the order's break."""
    parts = [_ruled(reference=f"R{i}", least=1, loss=5) for i in range(1, 4)]
    orders = _orders(parts, board_count=5, price="1-9:1,20-:0.5", sides={"R1": {"top"}})
    order = orders["C1"]
    # Need 15 falls in the gap between the two breaks; the order of 20 does not.
    assert order.need == 15
    assert order.order_qty == 20
    assert order.need_unit_price == -1.0
    assert order.overhead == pytest.approx(20 * 0.5 - 15 * 0.5)


def _details_line(summary):
    """Return the direct-cost line of the compact summary."""
    return format_bom_estimate_summary(summary, 2, "Economic")[1]


def _crossing(boards, refs):
    """Estimate refs on one code with rules that can reach a cheaper break."""
    parts = [_ruled(reference=f"R{i}", least=1, loss=2) for i in range(1, refs + 1)]
    return _estimate(
        parts,
        board_count=boards,
        price="1-9:1.00,10-29:0.80",
        sides={p["reference"]: {"top"} for p in parts},
    )


def test_crossing_a_break_without_changing_the_total_adds_nothing():
    """Need 8 at $1.00 and the order of 10 at $0.80 both cost $8.00."""
    result = _crossing(boards=2, refs=4)
    assert result.component_cost == pytest.approx(8.0)
    assert result.quantity_overhead_cost == pytest.approx(0.0)
    assert "(incl." not in _details_line(result)


def test_rules_that_lower_the_total_report_negative_overhead():
    """Need 9 at $1.00 is $9.00; the order of 11 at $0.80 is $8.80."""
    result = _crossing(boards=3, refs=3)
    assert result.component_cost == pytest.approx(8.8)
    assert result.quantity_overhead_cost == pytest.approx(-0.2)
    assert "(incl." not in _details_line(result)


def test_minimum_at_a_flat_price_reports_the_extra_pieces():
    """A minimum of 20 for a need of 6 adds 14 pieces at the flat price."""
    result = _estimate(
        [_ruled(reference=f"R{i}", least=20, loss=0) for i in (1, 2, 3)],
        board_count=2,
        price="1-:0.50",
        sides={"R1": {"top"}, "R2": {"top"}, "R3": {"top"}},
    )
    assert result.component_cost == pytest.approx(10.0)
    assert result.quantity_overhead_cost == pytest.approx(7.0)
    assert "(incl. $7.00 JLC minimums/attrition)" in _details_line(result)


def test_unpriced_code_counts_missing_and_adds_no_overhead():
    """A code with no price is counted missing and costs nothing."""
    result = _estimate([_ruled()], price="", sides={"R1": {"top"}})
    assert result.missing_prices == 1
    assert result.component_cost == 0
    assert result.quantity_overhead_cost == 0
    order = _orders([_ruled()], price="", sides={"R1": {"top"}})["C1"]
    assert order.cost is None
    assert order.overhead == 0.0


@pytest.mark.parametrize("bad", ["", "abc", -5, True, 1.5])
def test_unusable_rule_values_mean_unknown(bad):
    """A blank, text, negative or bool rule is not a fetched value."""
    row = _ruled(least=bad, loss=bad)
    order = _orders([row], sides={"R1": {"top"}})["C1"]
    assert order.least_number is None
    assert order.loss_number is None
    assert not order.rules_known
    assert order.order_qty == order.need


def test_zero_rule_is_a_real_value():
    """Zero is a fetched rule, not a missing one."""
    order = _orders([_ruled(least=0, loss=0)], sides={"R1": {"top"}})["C1"]
    assert order.rules_known
    assert order.order_qty == order.need


@pytest.mark.parametrize(
    ("rows", "sides"),
    [
        (
            [_ruled("R1", least=1, loss=2)] * 2 + [_ruled("R2", least=1, loss=2)],
            {"R1": {"top", "bottom"}, "R2": {"top"}},
        ),
        (
            [_ruled("R1"), _part(reference="R2"), _part(reference="R3")],
            {"R1": {"top"}, "R2": {"top"}, "R3": {"top"}},
        ),
        (
            [_ruled("R1"), _ruled("R2"), _ruled("R3", exclude_from_pos=1)],
            {"R1": {"top"}, "R2": {"bottom"}, "R3": {"bottom"}},
        ),
        ([_ruled("R1"), _ruled("R2"), _ruled("")], None),
    ],
    ids=("panel-copies", "only-rules", "only-on-a-side", "no-side-map"),
)
def test_order_costs_without_each_reference_match_the_remaining_order(
    rows: list[dict], sides: dict[str, set[str]]
) -> None:
    """Each cost is the order the code's other rows would place on their own.

    Removing a reference removes all its panel copies, the rules only it
    carries, and a side only it occupies.
    """
    price = "1-9:0.05,10-29:0.02,30-:0.01"
    costs = order_costs_without_each_reference(
        rows, 3, lambda _lcsc: {"price": price}, sides
    )

    for reference in {row["reference"] for row in rows}:
        rest = [row for row in rows if row["reference"] != reference]
        expected = _orders(rest, board_count=3, price=price, sides=sides)["C1"].cost
        assert costs[("C1", reference)] == pytest.approx(expected)


def test_order_costs_without_a_code_s_only_reference_are_zero() -> None:
    """A code left with no rows orders nothing."""
    costs = order_costs_without_each_reference(
        [_ruled("R1"), _ruled("R1")], 2, lambda _lcsc: {"price": "1-:0.01"}
    )

    assert costs == {("C1", "R1"): 0.0}

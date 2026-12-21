"""Tests for BOM estimator business logic."""

from unittest.mock import Mock

import pytest

from bom_estimation import (
    DEFAULT_PRICING,
    AssemblyPricing,
    build_bom_estimate_view_model,
    build_standard_mode_context,
    calculate_bom_estimate,
    format_part_bom_price_label,
    prepare_bom_price_labels,
)


def _part(lcsc="C1", **overrides):
    """Return a populated SMT BOM row with optional scenario-specific fields."""
    part = {
        "lcsc": lcsc,
        "exclude_from_bom": 0,
        "pad_count": 1,
        "has_tht": 0,
        "assembly_flags": '{"exclude_from_pos": false, "is_dnp": false}',
    }
    part.update(overrides)
    return part


def _estimate(parts, board_count=5, price="1-:1.00", part_type="Basic", **options):
    """Estimate one scenario with a uniform component detail response."""
    return calculate_bom_estimate(
        parts,
        board_count,
        lambda _lcsc: {"price": price, "type": part_type},
        **options,
    )


def test_calculate_bom_estimate_missing_price_counts_unknown_lcsc_price():
    """Missing price bands increment diagnostics and keep component cost zero."""
    parts = [_part("C404", pad_count=2)]

    summary = _estimate(parts, price="")

    assert summary.component_cost == 0.0
    assert summary.missing_prices == 1


def test_calculate_bom_estimate_computes_fixed_cost_without_policy_kwargs():
    """Fixed costs are computed via the current pricing model inputs only."""
    parts = [_part("C100")]

    summary = _estimate(parts, board_count=10)

    assert summary.fixed_cost > 0
    assert summary.assembly_cost >= summary.fixed_cost
    assert summary.variable_assembly_cost > 0


def test_standard_fees_apply_for_standard_smt_part():
    """Standard fixed fees apply for standard parts even when assembly process is SMT."""
    parts = [
        _part("CSTD1", pad_count=2, assembly_process="SMT", component_product_type=2)
    ]

    summary = _estimate(
        parts,
        board_count=2,
        pricing=AssemblyPricing(
            standard_setup_fee=4.0,
            standard_stencil_fee=1.2,
            standard_part_fee=0.5,
        ),
        board_standard=True,
        smt_populated_sides=1,
    )

    # 4.0 setup + 1.2 stencil + 0.5 standard_part + 4*0.0016 smt joints
    expected_assembly = 4.0 + 1.2 + 0.5 + 4 * DEFAULT_PRICING.smt_per_joint_fee
    assert summary.component_cost == pytest.approx(2.000, abs=1e-3)
    assert summary.assembly_cost == pytest.approx(expected_assembly, abs=1e-3)


def test_standard_fees_are_orthogonal_to_tht_fees():
    """Standard and THT fixed-fee policies can apply together when both conditions are true."""
    parts = [
        _part(
            "CSTD2",
            pad_count=2,
            has_tht=1,
            assembly_process="THT",
            component_product_type=2,
        ),
        _part("CSMT2", assembly_process="SMT", component_product_type=0),
    ]

    summary = _estimate(
        parts,
        board_count=3,
        price="1-:0.80",
        pricing=AssemblyPricing(
            standard_setup_fee=2.0,
            standard_stencil_fee=0.5,
            standard_part_fee=1.0,
        ),
        board_standard=True,
        smt_populated_sides=1,
    )

    # 3.5 tht_setup + 2.0 standard_setup + 0.5 stencil + 1.0 standard_part + 6*0.0157 + 3*0.0016
    expected_assembly = (
        DEFAULT_PRICING.tht_setup_fee
        + 2.0
        + 0.5
        + 1.0
        + 6 * DEFAULT_PRICING.tht_per_joint_fee
        + 3 * DEFAULT_PRICING.smt_per_joint_fee
    )
    assert summary.component_cost == pytest.approx(4.800, abs=1e-3)
    assert summary.assembly_cost == pytest.approx(expected_assembly, abs=1e-3)


def test_standard_fees_do_not_apply_for_non_standard_parts():
    """Non-standard parts do not incur standard fixed fees."""
    parts = [_part("CNONSTD", assembly_process="SMT", component_product_type=0)]

    summary = _estimate(
        parts,
        board_count=4,
        price="1-:0.50",
        pricing=AssemblyPricing(
            standard_setup_fee=99.0,
            standard_part_fee=99.0,
        ),
        board_standard=False,
    )

    P = DEFAULT_PRICING
    # 8.0 setup + 1.5 stencil + 4*0.0016 smt joints
    expected_assembly = (
        P.economic_setup_fee + P.economic_stencil_fee + 4 * P.smt_per_joint_fee
    )
    assert summary.component_cost == pytest.approx(2.000, abs=1e-3)
    assert summary.assembly_cost == pytest.approx(expected_assembly, abs=1e-3)


def test_standard_per_side_base_fees_and_all_smt_surcharge_apply():
    """Standard base fees apply per populated SMT side and surcharge all SMT LCSC values."""
    parts = [
        _part("CSTD3", pad_count=2, assembly_process="SMT", component_product_type=2),
        _part("CBASIC3", assembly_process="SMT", component_product_type=0),
    ]

    summary = _estimate(
        parts,
        board_count=1,
        board_standard=True,
        smt_populated_sides=2,
    )

    P = DEFAULT_PRICING
    # (25+7.8)*2 setup+stencil + 2*1.5 standard_part + 3*0.0016 smt joints
    expected_assembly = (
        (P.standard_setup_fee + P.standard_stencil_fee) * 2
        + 2 * P.standard_part_fee
        + 3 * P.smt_per_joint_fee
    )
    assert summary.component_cost == pytest.approx(2.000, abs=1e-3)
    assert summary.assembly_cost == pytest.approx(expected_assembly, abs=1e-3)


def test_cost_breakdown_fields_sum_to_total_and_per_board():
    """Breakdown buckets should reconcile with assembly and total costs."""
    parts = [
        _part("C101", pad_count=2, assembly_process="SMT", component_product_type=0)
    ]

    summary = _estimate(
        parts,
        part_type="Extended",
        board_standard=False,
    )

    P = DEFAULT_PRICING
    assert summary.component_cost == pytest.approx(5.000, abs=1e-3)
    assert summary.fixed_cost == pytest.approx(
        P.economic_setup_fee + P.economic_stencil_fee, abs=1e-3
    )
    assert summary.economic_setup_cost == pytest.approx(P.economic_setup_fee, abs=1e-3)
    assert summary.stencil_cost == pytest.approx(P.economic_stencil_fee, abs=1e-3)
    assert round(summary.tht_setup_cost, 3) == 0.000
    assert round(summary.standard_setup_cost, 3) == 0.000
    assert summary.extended_cost == pytest.approx(P.extended_part_fee, abs=1e-3)
    assert round(summary.standard_part_surcharge_cost, 3) == 0.000
    assert summary.variable_assembly_cost == pytest.approx(
        10 * P.smt_per_joint_fee, abs=1e-3
    )
    assert summary.smt_joint_count == 10
    assert summary.tht_joint_count == 0
    expected_assembly = (
        P.economic_setup_fee
        + P.economic_stencil_fee
        + P.extended_part_fee
        + 10 * P.smt_per_joint_fee
    )
    assert summary.assembly_cost == pytest.approx(expected_assembly, abs=1e-3)
    assert summary.total_cost == pytest.approx(5.0 + expected_assembly, abs=1e-3)
    assert summary.cost_per_board == pytest.approx(
        (5.0 + expected_assembly) / 5, abs=1e-3
    )


def test_standard_surcharge_and_joint_counts_are_reported_separately():
    """UI-facing summary fields expose joint counts and standard surcharge cleanly."""
    parts = [
        _part("CSTDUI", pad_count=2, assembly_process="SMT", component_product_type=2),
        _part(
            "CTHTUI",
            has_tht=1,
            assembly_process="Wave soldering",
            component_product_type=2,
        ),
    ]

    summary = _estimate(
        parts,
        board_count=2,
        board_standard=True,
        smt_populated_sides=1,
    )

    assert summary.smt_joint_count == 4
    assert summary.tht_joint_count == 2
    assert summary.standard_part_surcharge_cost == pytest.approx(
        DEFAULT_PRICING.standard_part_fee, abs=1e-3
    )


def test_dnp_parts_are_excluded_from_bom_estimator_counts():
    """DNP rows should not contribute to component or assembly totals."""
    parts = [
        _part("C401", pad_count=2, assembly_process="SMT", component_product_type=0),
        _part(
            "C402",
            pad_count=2,
            assembly_process="SMT",
            component_product_type=2,
            assembly_flags='{"exclude_from_pos": false, "is_dnp": true}',
        ),
    ]

    summary = _estimate(parts, board_standard=False)

    assert summary.component_cost == pytest.approx(5.000, abs=1e-3)


def test_build_bom_estimate_view_model_handles_empty_parts():
    """Empty part lists produce the expected empty-state label."""
    view_model = build_bom_estimate_view_model(
        parts=[],
        board_count=5,
        get_part_details=lambda _lcsc: {},
        standard_context={"board_standard": False},
    )

    assert view_model["summary"] is None
    assert view_model["highlight_refs"] == set()
    assert view_model["summary_label"] == "BOM Estimate (5 boards): no parts"


def test_build_bom_estimate_view_model_handles_no_assigned_bom_parts():
    """Parts without assigned BOM rows produce the no-assigned state."""
    view_model = build_bom_estimate_view_model(
        parts=[
            {"reference": "R1", "lcsc": "", "exclude_from_bom": 0},
            {"reference": "R2", "lcsc": "C2", "exclude_from_bom": 1},
        ],
        board_count=10,
        get_part_details=lambda _lcsc: {},
        standard_context={"board_standard": False},
    )

    assert view_model["summary"] is None
    assert view_model["highlight_refs"] == set()
    assert (
        view_model["summary_label"] == "BOM Estimate (10 boards): no assigned BOM parts"
    )


def test_build_standard_mode_context_combines_policy_signals():
    """Standard mode turns on when any pure policy trigger is active."""
    context = build_standard_mode_context(
        manual_enabled=False,
        board_count=51,
        populated_refs={"R1", "R2"},
        populated_sides={"top", "bottom"},
        smt_populated_sides={"top"},
        standard_part_refs={"R1"},
    )

    assert context["board_standard"] is True
    assert context["signals"] == {
        "manual_enabled": False,
        "quantity_over_50": True,
        "standard_part_present": True,
        "multi_side_populated": True,
    }
    assert context["smt_populated_sides"] == 1


def test_build_standard_mode_context_highlights_standard_parts_and_multiside_refs():
    """Highlight refs include standard parts and all populated refs for multi-side boards."""
    context = build_standard_mode_context(
        manual_enabled=False,
        board_count=5,
        populated_refs={"R1", "R2", "R3"},
        populated_sides={"top", "bottom"},
        smt_populated_sides={"top", "bottom"},
        standard_part_refs={"R2"},
    )

    assert context["trigger_references"] == {"R1", "R2", "R3"}

    single_side_context = build_standard_mode_context(
        manual_enabled=False,
        board_count=5,
        populated_refs={"R1", "R2", "R3"},
        populated_sides={"top"},
        smt_populated_sides={"top"},
        standard_part_refs={"R2"},
    )

    assert single_side_context["trigger_references"] == {"R2"}
    assert (
        format_part_bom_price_label(
            {"lcsc": "C1", "exclude_from_bom": 0},
            {"price": ""},
            board_count=5,
        )
        == "N/A"
    )
    assert (
        format_part_bom_price_label(
            {"lcsc": "", "exclude_from_bom": 0},
            {"price": "1-:0.10"},
            board_count=5,
        )
        == ""
    )


def test_prepare_bom_price_labels_groups_demand_and_preserves_row_mapping() -> None:
    """Shared assignments use one tier lookup; excluded rows add no cost; unnamed rows count toward their code's order."""
    parts = [
        {"reference": "R1", "lcsc": "C1", "exclude_from_bom": 0},
        {"reference": "R2", "lcsc": "C1", "exclude_from_bom": 0},
        {"reference": "R3", "lcsc": "C2", "exclude_from_bom": 0},
        {"reference": "R4", "lcsc": "C3", "exclude_from_bom": 1},
        {"reference": "R5", "lcsc": "", "exclude_from_bom": 0},
        {"lcsc": "C4", "exclude_from_bom": 0},
    ]
    get_details = Mock(
        side_effect={
            "C1": {"price": "1-9:1.00,10-:0.50"},
            "C2": {"price": "5-:0.20"},
            "C4": {"price": "1-:1.00"},
        }.get
    )
    labels = prepare_bom_price_labels(
        parts,
        board_count=5,
        get_part_details=get_details,
    )
    assert labels == {
        "R1": "$2.5000",
        "R2": "$2.5000",
        "R3": "$1.0000",
        "R4": "",
        "R5": "",
    }
    assert [call.args for call in get_details.call_args_list] == [
        ("C1",),
        ("C2",),
        ("C4",),
    ]


def test_hover_note_is_built_once_per_code(monkeypatch) -> None:
    """A code's order note is shared by its references, not rebuilt for each."""
    from bom_estimation import view

    calls = []
    real = view._order_note

    def counting(order):
        calls.append(order.lcsc)
        return real(order)

    monkeypatch.setattr(view, "_order_note", counting)
    parts = [
        {
            "reference": f"R{i}",
            "lcsc": "C1",
            "exclude_from_bom": 0,
            "least_number": 20,
            "loss_number": 10,
        }
        for i in range(1, 4)
    ]
    _values, _labels, notes = view._prepare_bom_prices(
        parts, 5, lambda _lcsc: {"price": "1-:0.01"}
    )
    assert calls == ["C1"]
    assert len(notes) == 3
    assert len(set(notes.values())) == 1


def test_repeated_reference_shares_its_codes_order_by_distinct_references() -> None:
    """A reference repeated on one code (a panel) splits the order once per reference."""
    from bom_estimation import view

    parts = [
        {
            "reference": reference,
            "lcsc": "C1",
            "exclude_from_bom": 0,
            "pad_count": 1,
            "has_tht": 0,
            "least_number": 20,
            "loss_number": 0,
        }
        for reference in ("R1", "R1", "R2")
    ]
    values, _labels, _notes = view._prepare_bom_prices(
        parts, 2, lambda _lcsc: {"price": "1-:0.001", "type": "Basic"}
    )
    summary = calculate_bom_estimate(
        parts, 2, lambda _lcsc: {"price": "1-:0.001", "type": "Basic"}
    )
    assert summary.component_cost == pytest.approx(0.02)
    assert sum(value for value in values.values() if value is not None) == (
        pytest.approx(summary.component_cost)
    )

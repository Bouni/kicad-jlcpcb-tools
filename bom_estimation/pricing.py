"""Pricing models and cost-calculation engine for BOM estimation.

This module is intentionally pure and UI-agnostic so pricing behavior can be
reviewed and tested independently from enrichment transport and presentation.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Set as AbstractSet
import contextlib
from dataclasses import dataclass, field
import json
from math import isfinite
import re
from typing import Optional

from .assembly_mode import (
    ComponentProductType,
    classify_component_product_type,
    quantity_rule,
)


@dataclass
class AssemblyPricing:
    """JLC assembly fee schedule in USD.

    Each field represents one pricing rule input to the estimator.
    Update this dataclass when JLC pricing changes; estimator tests should then
    be updated to document the new expected totals.
    """

    # THT assembly
    #
    tht_setup_fee: float = 3.55
    """One-time THT setup charge per order."""
    tht_per_joint_fee: float = 0.0163
    """Per-pad fee for wave/THT soldering."""

    # SMT assembly (joint-level)
    #
    smt_per_joint_fee: float = 0.0016
    """Per-pad fee for SMT placement."""

    # Extended part surcharge (Economic mode only)
    #
    extended_part_fee: float = 3.04
    """Per distinct extended-part LCSC code fee in Economic mode."""

    # Standard mode fixed fees
    #
    standard_setup_fee: float = 25.4
    """Per-populated-SMT-side setup fee in Standard mode."""
    standard_part_fee: float = 1.52
    """Per distinct SMT LCSC code fee in Standard mode."""
    standard_stencil_fee: float = 7.8
    """Per-populated-SMT-side stencil fee in Standard mode."""

    # Economic mode fixed fees
    #
    economic_setup_fee: float = 8.12
    """One-time setup fee in Economic mode."""
    economic_stencil_fee: float = 1.52
    """One-time stencil fee in Economic mode."""


@dataclass
class BomEstimateSummary:
    """Typed result payload for BOM estimate totals and diagnostics.

    Buckets are designed to let UI show non-overlapping categories while still
    preserving fields needed for pricing diagnostics and tests.
    """

    component_cost: float = 0.0
    fixed_cost: float = 0.0
    tht_setup_cost: float = 0.0
    economic_setup_cost: float = 0.0
    standard_setup_cost: float = 0.0
    stencil_cost: float = 0.0
    extended_cost: float = 0.0
    standard_part_surcharge_cost: float = 0.0
    variable_assembly_cost: float = 0.0
    assembly_cost: float = 0.0
    total_cost: float = 0.0
    cost_per_board: float = 0.0
    # What JLC's minimums and attrition add to component_cost: each code's
    # order cost less the cost of only the pieces the boards need, each priced
    # at its own break. Negative when the order lands in a cheaper break.
    quantity_overhead_cost: float = 0.0
    missing_prices: int = 0
    bom_part_count: int = 0
    smt_joint_count: int = 0
    tht_joint_count: int = 0


DEFAULT_PRICING = AssemblyPricing()


@dataclass
class _AssemblyScan:
    """Intermediate state gathered while scanning BOM rows."""

    tht_present: bool = False
    standard_present: bool = False
    populated_part_present: bool = False
    tht_joints: int = 0
    smt_joints: int = 0
    extended_lcsc: set[str] = field(default_factory=set)
    smt_lcsc: set[str] = field(default_factory=set)


@dataclass
class _PricingRunContext:
    """Per-estimate runtime state for part-detail lookups.

    Keeps one callback and one in-memory cache so helper functions can share
    detail fetches without repeatedly threading both objects through signatures.
    """

    get_part_details: Callable[[str], dict]
    details_cache: dict[str, dict] = field(default_factory=dict)

    def get_cached_part_details(self, lcsc: str) -> dict:
        """Fetch and cache part details by LCSC code."""
        details = self.details_cache.get(lcsc)
        if details is None:
            details = self.get_part_details(lcsc)
            self.details_cache[lcsc] = details
        return details


def get_unit_price(quantity: int, prices: str) -> float:
    """Resolve quantity-tiered unit price from encoded price bands.

    The expected encoding is ``"min-max:price"`` comma-separated, e.g.
    ``"1-9:0.12,10-99:0.08,100-:0.05"`` where ``100-`` means open-ended.

    Bounds are **closed on both ends**: ``"1-9"`` covers ``q in [1, 9]``,
    ``"10-99"`` covers ``q in [10, 99]``, and so on. This matches JLC's
    ``qFrom``/``qTo`` bracket convention (see ``common/translate.py``)
    where the next bracket starts at ``qTo + 1``.

    Returns ``-1.0`` when no valid tier can be resolved.
    """
    if not prices:
        return -1.0

    bands = []
    for token in prices.split(","):
        try:
            quantity_range, price = token.split(":", maxsplit=1)
            lower_s, upper_s = quantity_range.split("-", maxsplit=1)
            lower = int(lower_s)
            upper = int(upper_s) if upper_s else None
            unit_price = float(price)
        except ValueError:
            continue
        if not isfinite(unit_price) or unit_price < 0:
            unit_price = -1.0
        bands.append((lower, upper, unit_price))

    if not bands:
        return -1.0

    bands.sort(key=lambda x: x[0])
    if quantity <= bands[0][0]:
        return bands[0][2]

    for lower, upper, unit_price in bands:
        if upper is None and quantity >= lower:
            return unit_price
        if upper is not None and lower <= quantity <= upper:
            return unit_price

    return -1.0


def parse_price(value: object, quantity: int = 1) -> Optional[float]:  # noqa: UP045
    """Extract numeric price from price display string, tier band, or numeric value."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if float(value) >= 0 else None
    text = str(value).strip()
    if not text:
        return None

    dollar_match = re.search(r"\$\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?)", text)
    if dollar_match:
        try:
            return float(dollar_match.group(1).replace(",", ""))
        except ValueError:
            pass

    unit_price = get_unit_price(quantity, text)
    if unit_price >= 0:
        return unit_price

    try:
        val = float(text.replace(",", ""))
        if val >= 0:
            return val
    except ValueError:
        pass

    return None


def price_sort_key(
    value: object,
    ascending: bool = True,
    quantity: int = 1,
    *,
    zero_is_missing: bool = False,
) -> tuple[int, float, str]:
    """Sort key for prices, sorting valid prices numerically and errors/blanks at the end.

    With ``zero_is_missing``, a price of zero sorts with the errors and blanks.
    """
    price = parse_price(value, quantity=quantity)
    if price is not None and (price > 0 or not zero_is_missing):
        return (0, price if ascending else -price, "")
    text = "" if value is None else str(value).strip()
    return (1, 0.0, text.casefold())


def price_sort_collation(
    a: str, b: str, ascending: bool = True, quantity: int = 1
) -> int:
    """Collation for use in sqlite when ordering by Price.

    The catalog lists some parts at a price of zero (``1-:0.000``), which the
    part selector shows as "Error in price data", so a zero price sorts last
    with the missing ones rather than first among the cheapest.
    """
    if a == b:
        return 0
    ka = price_sort_key(a, ascending, quantity=quantity, zero_is_missing=True)
    kb = price_sort_key(b, ascending, quantity=quantity, zero_is_missing=True)
    if ka == kb:
        return (a > b) - (a < b)
    return (ka > kb) - (ka < kb)


def is_tht_part(part: Mapping[str, object]) -> bool:
    """Return True if metadata indicates a through-hole part."""
    if part.get("has_tht") is not None:
        return bool(part.get("has_tht"))

    assembly_process = str(part.get("assembly_process") or "").lower()
    return (
        "through" in assembly_process
        or "wave" in assembly_process
        or "tht" in assembly_process
    )


def get_assembly_flags(part: Mapping[str, object]) -> dict[str, object]:
    """Read legacy JSON flags, with explicitly supplied current fields taking precedence."""
    try:
        stored = json.loads(str(part.get("assembly_flags") or "{}"))
    except (json.JSONDecodeError, TypeError, ValueError):
        stored = {}
    flags = stored if isinstance(stored, dict) else {}
    flags.update(
        (key, part[key])
        for key in ("exclude_from_bom", "exclude_from_pos", "is_dnp")
        if key in part
    )
    return flags


def _safe_int(value: object, default: int = 0) -> int:
    """Best-effort integer conversion for persisted metadata fields."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float, str)):
        with contextlib.suppress(ValueError, TypeError):
            return int(value)
    return default


def _create_empty_summary() -> BomEstimateSummary:
    """Create an initialized BOM estimate summary payload."""
    return BomEstimateSummary()


def _collect_billable_bom_parts(
    parts: Iterable[Mapping[str, object]],
) -> list[Mapping[str, object]]:
    """Filter parts down to BOM-assigned, non-DNP rows."""
    bom_parts: list[Mapping[str, object]] = []
    for part in parts:
        if part.get("exclude_from_bom") or not str(part.get("lcsc") or ""):
            continue
        flags = get_assembly_flags(part)
        if bool(flags.get("is_dnp", False)):
            continue
        bom_parts.append(part)
    return bom_parts


@dataclass(frozen=True)
class LcscOrder:
    """What one LCSC code is ordered and priced at.

    ``order_qty`` is ``max(least_number, need + loss_number * sides)`` when both
    JLC rules are known, otherwise just ``need``.
    """

    lcsc: str
    references: tuple[str, ...]
    need: int
    sides: int
    least_number: Optional[int]
    loss_number: Optional[int]
    order_qty: int
    unit_price: float
    need_unit_price: float

    @property
    def rules_known(self) -> bool:
        """Return True when both JLC rules are known."""
        return self.least_number is not None and self.loss_number is not None

    @property
    def cost(self) -> Optional[float]:
        """Return the order cost, or None when the code has no price."""
        if self.unit_price < 0:
            return None
        return self.unit_price * self.order_qty

    @property
    def overhead(self) -> float:
        """Return what the JLC rules add to the cost of only the pieces needed.

        This is the order cost less ``need`` pieces at ``need_unit_price``, so
        it is negative when the extra pieces reach a cheaper price break. A
        need that no price break covers is priced at the order's own break.
        """
        cost = self.cost
        if cost is None:
            return 0.0
        need_price = (
            self.need_unit_price if self.need_unit_price >= 0 else self.unit_price
        )
        return cost - self.need * need_price


def _first_rule(rows: list[Mapping[str, object]], key: str) -> Optional[int]:
    """Return the first usable value of a JLC rule, or None if no row has one.

    Only what ``quantity_rule`` accepts counts; anything else means the rule is
    not known.
    """
    for row in rows:
        value = row.get(key)
        rule = quantity_rule(value)
        if rule is not None:
            return rule
    return None


def _rows_by_code(
    bom_parts: Iterable[Mapping[str, object]],
) -> dict[str, list[Mapping[str, object]]]:
    """Group billable rows by LCSC code, keeping their order."""
    rows_by_code: dict[str, list[Mapping[str, object]]] = {}
    for part in bom_parts:
        rows_by_code.setdefault(str(part.get("lcsc") or ""), []).append(part)
    return rows_by_code


def _placed_sides(
    rows: list[Mapping[str, object]],
    sides: Optional[Mapping[str, AbstractSet[str]]],
) -> dict[str, set[str]]:
    """Map each side a code's placed rows occupy to the references placed there.

    Without a ``sides`` map, every placed reference counts as on one side.
    """
    placed_sides: dict[str, set[str]] = {}
    for row in rows:
        if bool(get_assembly_flags(row).get("exclude_from_pos", False)):
            continue
        reference = str(row.get("reference") or "")
        for side in ("",) if sides is None else sides.get(reference, ()):
            placed_sides.setdefault(side, set()).add(reference)
    return placed_sides


def _order_quantity(
    need: int, side_count: int, least_number: Optional[int], loss_number: Optional[int]
) -> int:
    """Return what JLC orders for ``need`` pieces under its rules, when known."""
    if least_number is None or loss_number is None:
        return need
    return max(least_number, need + loss_number * side_count)


def build_lcsc_orders(
    bom_parts: Iterable[Mapping[str, object]],
    board_count: int,
    get_part_details: Callable[[str], dict],
    sides: Optional[Mapping[str, AbstractSet[str]]] = None,
) -> dict[str, LcscOrder]:
    """Work out the order JLC would charge for each LCSC code.

    ``bom_parts`` is the output of ``_collect_billable_bom_parts``. A row is
    placed when its ``exclude_from_pos`` flag is false. With a ``sides`` map,
    which gives the sides of each reference's footprints, attrition applies
    once per distinct side the code's placed references occupy; without one, a
    code with any placed row counts one side.
    """
    orders: dict[str, LcscOrder] = {}
    for lcsc, rows in _rows_by_code(bom_parts).items():
        side_count = len(_placed_sides(rows, sides))
        need = board_count * len(rows)
        least_number = _first_rule(rows, "least_number")
        loss_number = _first_rule(rows, "loss_number")
        order_qty = _order_quantity(need, side_count, least_number, loss_number)
        details = get_part_details(lcsc)
        price = str(details.get("price") or "")
        orders[lcsc] = LcscOrder(
            lcsc=lcsc,
            references=tuple(
                str(row["reference"]) for row in rows if row.get("reference")
            ),
            need=need,
            sides=side_count,
            least_number=least_number,
            loss_number=loss_number,
            order_qty=order_qty,
            unit_price=get_unit_price(order_qty, price),
            need_unit_price=get_unit_price(need, price),
        )
    return orders


def order_costs_without_each_reference(
    bom_parts: Iterable[Mapping[str, object]],
    board_count: int,
    get_part_details: Callable[[str], dict],
    sides: Optional[Mapping[str, AbstractSet[str]]] = None,
) -> dict[tuple[str, str], Optional[float]]:
    """Return what each code's order would cost without each of its references.

    Keys are ``(lcsc, reference)``, and the cost is that of
    ``build_lcsc_orders`` over the code's other rows: 0.0 when none remain,
    None when the code has no price. The remaining rows' need, sides and
    rules follow from counts kept for the whole code, so a code shared by
    many references takes one pass, not one pass per reference.
    """
    costs: dict[tuple[str, str], Optional[float]] = {}
    for lcsc, rows in _rows_by_code(bom_parts).items():
        counts: dict[str, int] = {}
        for row in rows:
            reference = str(row.get("reference") or "")
            counts[reference] = counts.get(reference, 0) + 1
        placed_sides = _placed_sides(rows, sides)
        rules = {
            key: [
                (str(row.get("reference") or ""), rule)
                for row in rows
                if (rule := quantity_rule(row.get(key))) is not None
            ]
            for key in ("least_number", "loss_number")
        }
        price = str(get_part_details(lcsc).get("price") or "")
        unit_prices: dict[int, float] = {}
        for reference, count in counts.items():
            if count == len(rows):
                costs[(lcsc, reference)] = 0.0
                continue
            side_count = sum(
                1
                for placed in placed_sides.values()
                if len(placed) > 1 or reference not in placed
            )
            least_number, loss_number = (
                next((rule for owner, rule in rules[key] if owner != reference), None)
                for key in ("least_number", "loss_number")
            )
            order_qty = _order_quantity(
                board_count * (len(rows) - count),
                side_count,
                least_number,
                loss_number,
            )
            if order_qty not in unit_prices:
                unit_prices[order_qty] = get_unit_price(order_qty, price)
            unit_price = unit_prices[order_qty]
            costs[(lcsc, reference)] = (
                None if unit_price < 0 else unit_price * order_qty
            )
    return costs


def _scan_assembly_state(
    bom_parts: Iterable[Mapping[str, object]],
    board_count: int,
    *,
    run_context: _PricingRunContext,
) -> _AssemblyScan:
    """Scan BOM rows to collect assembly-mode and surcharge metrics."""
    scan = _AssemblyScan()

    for part in bom_parts:
        lcsc = str(part.get("lcsc") or "")
        details = run_context.get_cached_part_details(lcsc)

        exclude_from_pos = bool(part.get("exclude_from_pos", False))
        tht = is_tht_part(part)

        if not exclude_from_pos:
            product_type = classify_component_product_type(
                part.get("component_product_type")
            )
            if product_type == ComponentProductType.STANDARD_ONLY:
                scan.standard_present = True
            scan.populated_part_present = True
            joints = max(0, _safe_int(part.get("pad_count"))) * board_count
            if tht:
                scan.tht_present = True
                scan.tht_joints += joints
            else:
                scan.smt_joints += joints
                scan.smt_lcsc.add(lcsc)

        if str(details.get("type") or "") == "Extended" and not tht:
            scan.extended_lcsc.add(lcsc)

    return scan


def calculate_bom_estimate(
    parts: Iterable[Mapping],
    board_count: int,
    get_part_details: Callable[[str], dict],
    *,
    pricing: AssemblyPricing | None = None,
    board_standard: bool | None = None,
    smt_populated_sides: int = 0,
    sides: Optional[Mapping[str, AbstractSet[str]]] = None,
) -> BomEstimateSummary:
    """Calculate BOM and assembly estimate totals.

    The calculation proceeds in phases:
    1) collect billable BOM rows,
    2) compute direct component costs,
    3) scan assembly metadata/joint counts,
    4) apply mode-specific setup/surcharge rules,
    5) roll up totals and per-board value.
    """
    p = pricing if pricing is not None else DEFAULT_PRICING
    _tht_setup_fee = p.tht_setup_fee
    _tht_per_joint_fee = p.tht_per_joint_fee
    _smt_per_joint_fee = p.smt_per_joint_fee
    _extended_part_fee = p.extended_part_fee
    _standard_setup_fee = p.standard_setup_fee
    _standard_part_fee = p.standard_part_fee
    _economic_setup_fee = p.economic_setup_fee
    _economic_stencil_fee = p.economic_stencil_fee
    _standard_stencil_fee = p.standard_stencil_fee
    summary = _create_empty_summary()

    # Phase 1: keep only BOM-eligible rows with assigned LCSC code.
    bom_parts = _collect_billable_bom_parts(parts)
    summary.bom_part_count = len(bom_parts)
    if not bom_parts:
        return summary

    run_context = _PricingRunContext(get_part_details=get_part_details)

    # Phase 2: per-code order quantity (JLC minimum and attrition) and price.
    for order in build_lcsc_orders(
        bom_parts,
        board_count,
        run_context.get_cached_part_details,
        sides=sides,
    ).values():
        cost = order.cost
        if cost is None:
            summary.missing_prices += 1
            continue
        summary.component_cost += cost
        summary.quantity_overhead_cost += order.overhead

    # Phase 3: assembly mode signals, joints, and surcharge sets.
    scan = _scan_assembly_state(
        bom_parts,
        board_count,
        run_context=run_context,
    )
    # Phase 4: fixed fees and stencil/setup rules by mode.
    if scan.tht_present:
        summary.tht_setup_cost += _tht_setup_fee

    board_is_standard = (
        scan.standard_present if board_standard is None else board_standard
    )
    if not board_is_standard and scan.populated_part_present:
        summary.economic_setup_cost += _economic_setup_fee

    if board_is_standard:
        side_count = max(0, int(smt_populated_sides or 0))
        if side_count > 0:
            summary.standard_setup_cost += _standard_setup_fee * side_count
            summary.stencil_cost += _standard_stencil_fee * side_count
    elif scan.smt_joints > 0:
        summary.stencil_cost += _economic_stencil_fee

    summary.fixed_cost = (
        summary.tht_setup_cost
        + summary.economic_setup_cost
        + summary.standard_setup_cost
        + summary.stencil_cost
    )

    summary.smt_joint_count = scan.smt_joints
    summary.tht_joint_count = scan.tht_joints
    summary.variable_assembly_cost += scan.tht_joints * _tht_per_joint_fee
    summary.variable_assembly_cost += scan.smt_joints * _smt_per_joint_fee

    # In Standard mode, JLC applies per-distinct-SMT-part surcharge regardless of
    # Extended/Basic classification. The Extended surcharge is Economic-only.
    if board_is_standard:
        summary.standard_part_surcharge_cost += len(scan.smt_lcsc) * _standard_part_fee
        summary.variable_assembly_cost += summary.standard_part_surcharge_cost
    else:
        summary.extended_cost += len(scan.extended_lcsc) * _extended_part_fee

    # Phase 5: final totals.
    summary.assembly_cost = (
        summary.fixed_cost + summary.extended_cost + summary.variable_assembly_cost
    )
    summary.total_cost = summary.component_cost + summary.assembly_cost
    if board_count > 0:
        summary.cost_per_board = summary.total_cost / board_count
    return summary


def calculate_part_bom_cost(
    part: Mapping[str, object], details: Mapping[str, object], board_count: int
) -> float | None:
    """Return the raw BOM contribution for a part, excluding fixed fees."""
    if part.get("exclude_from_bom"):
        return None

    lcsc = str(part.get("lcsc") or "")
    if not lcsc:
        return None

    unit_price = get_unit_price(board_count, str(details.get("price") or ""))
    if unit_price < 0:
        return None

    return unit_price * board_count

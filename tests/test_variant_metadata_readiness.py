"""Supplier readiness through native frame startup, workers, and reopening."""

from collections.abc import Iterator, Sequence
from typing import Any, Optional
from unittest.mock import patch

import pytest

from .native_window_support import _SelectableFootprint, focus, window_ui
from .native_wx_support import wait_until

__all__ = ["window_ui"]
pytestmark = pytest.mark.native_wx
STANDARD_METADATA = {
    "assembly_process": "SMT",
    "component_product_type": 2,
    "least_number": 5,
    "loss_number": 0,
}


def _standard_cell(
    ui: Any, variant: str = "", component_id: str = "component-1"
) -> tuple[Any, str]:
    model = ui.controller.model
    row = model.row_for_component(component_id)
    column = model.column_for(variant, "standard")
    return model.get_value(row, column), model.cell_style(row, column).status


def _price(ui: Any, component_id: str) -> tuple[Any, str]:
    """Return what a part adds to variant A's cost, and its price as text."""
    metadata = ui.controller.model._metadata_for(component_id, "A")
    return metadata.price, metadata.price_label


def _assert_classification(ui: Any, expected: Optional[bool], status: str) -> None:
    """Require every variant's classification and the visible estimate to agree."""
    for variant in ("", "A", "B"):
        assert _standard_cell(ui, variant) == (expected, status)
        model = ui.controller.model
        assert model.get_display(0, model.column_for(variant, "standard")) == (
            "✓" if expected else "—"
        )
    decision = ui.dialog.bom_estimator_decision
    assert decision.standard_only_refs == ({"R1"} if expected else set())
    assert decision.classification_missing_refs == (
        {"R1"} if expected is None else set()
    )
    assert not ui.messages


def _complete(ui: Any, classification: Optional[int] = 2, **extra: Any) -> None:
    """Publish provider data through the production thread and native CallAfter."""
    metadata = {**STANDARD_METADATA, "component_product_type": classification, **extra}
    ui.supplier.fetch_iter.side_effect = None
    ui.supplier.fetch_iter.return_value = iter([("C1", metadata)])
    ui.run_worker()
    wait_until(ui.wx, lambda: _standard_cell(ui)[1] != "pending")
    assert not ui.controller.assembly_lookup.pending


def test_unassigned_startup_needs_no_lookup_or_ordinary_enrichment_ui(
    window_ui: Any,
) -> None:
    """Unassigned native parts remain unknown without requesting supplier data."""
    window_ui.board.parts[0].SetField("LCSC", "")

    def check(ui: Any) -> None:
        assert _standard_cell(ui) == (None, "missing")
        assert not ui.pending_threads
        assert not ui.dialog.bom_estimator_decision.applicable
        ui.controller.render()
        assert _standard_cell(ui) == (None, "missing")
        assert ui.controller.session.reliable and not ui.messages

    with patch.object(
        window_ui.main.JLCPCBTools,
        "_get_enrichment_status_label",
        side_effect=AssertionError("Variant startup used the ordinary enrichment UI"),
    ) as helper:
        window_ui.run(check)
        helper.assert_not_called()


@pytest.mark.parametrize(
    "classification,expected",
    [(0, False), (2, True), (None, None)],
)
def test_background_classification_updates_standard_and_real_estimate(
    window_ui: Any, classification: Optional[int], expected: Optional[bool]
) -> None:
    """Supplier classification updates all cells and the frame's visible estimate."""

    def check(ui: Any) -> None:
        ui.catalog.parts["C1"] = {"stock": 123}
        ui.dialog.bom_estimator_board_count = 1
        ui.controller.refresh()

        def assert_catalog() -> None:
            model = ui.controller.model
            for variant in ("", "A", "B"):
                column = model.column_for(variant, "stock")
                assert model.get_value(0, column) == 123
                assert model.get_display(0, column) == "✓"
                assert "Available stock: 123" in model.cell_details(0, column)
                for field in ("stock", "lcsc"):
                    style = model.cell_style(0, model.column_for(variant, field))
                    assert (style.status, style.matches) == ("known", ("", "A", "B"))

        _assert_classification(ui, None, "pending")
        assert_catalog()
        assert len(ui.pending_threads) == 1
        _complete(ui, classification, stock=999)
        _assert_classification(ui, expected, "missing" if expected is None else "known")
        assert_catalog()
        if expected is None:
            ui.controller.refresh()
            wait_until(ui.wx, lambda: _standard_cell(ui)[1] == "pending")
            _assert_classification(ui, None, "pending")
            assert_catalog()
            _complete(ui, 0)
            _assert_classification(ui, False, "known")
            assert_catalog()

    window_ui.run(check)


def test_a_bottom_side_part_reaches_the_variant_assembly_decision(
    window_ui: Any,
) -> None:
    """A flipped footprint counts on the bottom, as outside a variant session."""
    window_ui.board.parts[0].IsFlipped = lambda: True

    def check(ui: Any) -> None:
        _complete(ui, 0)
        decision = ui.dialog.bom_estimator_decision
        assert decision.bottom_refs == {"R1"}
        assert decision.top_refs == set()
        assert decision.smt_populated_side_count == 1

    window_ui.run(check)


def test_known_classification_stays_visible_while_its_lookup_runs_and_fails(
    window_ui: Any,
) -> None:
    """Refreshing a classified part never blanks its Std cells or the estimate."""

    def settled(ui: Any) -> bool:
        return not ui.controller._render_queued

    def check(ui: Any) -> None:
        _complete(ui, 2, assembly_process="")
        _assert_classification(ui, True, "known")
        ui.controller.refresh()
        wait_until(ui.wx, lambda: settled(ui))
        assert set(ui.controller.assembly_lookup.pending) == {"C1"}
        _assert_classification(ui, True, "known")
        ui.supplier.fetch_iter.side_effect = RuntimeError("supplier unavailable")
        ui.run_worker()
        wait_until(
            ui.wx,
            lambda: not ui.controller.assembly_lookup.pending and settled(ui),
        )
        assert ui.controller.assembly_lookup.errors == {"C1"}
        _assert_classification(ui, True, "known")

    window_ui.run(check)


@pytest.mark.parametrize(
    "partial", [False, True], ids=["full-failure", "partial-failure"]
)
def test_failed_lookup_preserves_catalog_until_explicit_refresh(
    window_ui: Any, partial: bool
) -> None:
    """Keep completed facts and descriptions while retrying only unfinished parts."""
    if partial:
        extra = _SelectableFootprint(window_ui.board, "component-2", "R2")
        extra.SetField("LCSC", "C2")
        window_ui.board.parts.append(extra)
    failed_id, failed_code = ("component-2", "C2") if partial else ("component-1", "C1")

    def fetch(lcscs: Sequence[str]) -> Iterator[tuple[str, dict[str, Any]]]:
        assert set(lcscs) == ({"C1", "C2"} if partial else {"C1"})
        if partial:
            yield "C1", STANDARD_METADATA
        raise OSError("Supplier lookup failed")

    def check(ui: Any) -> None:
        ui.catalog.parts = {
            code: {"description": f"{code}: resistor\n10 kΩ ±1%"}
            for code in ("C1", "C2")
        }
        ui.controller.refresh()
        before = ui.controller.session.snapshot.source_token

        def assert_catalog() -> None:
            model = ui.controller.model
            for row, component in enumerate(model.rows):
                for variant in ("", "A", "B"):
                    assert ui.catalog.parts[component.lcsc]["description"] in (
                        model.cell_tooltip(row, model.column_for(variant, "lcsc"))
                    )
            assert ui.controller.session.read().source_token == before
            assert not ui.board.modified and not ui.messages

        assert _standard_cell(ui, "A", failed_id) == (None, "pending")
        assert_catalog()
        assert len(ui.pending_threads) == 1
        ui.supplier.fetch_iter.side_effect = fetch
        ui.run_worker()
        wait_until(ui.wx, lambda: _standard_cell(ui, "A", failed_id) == (None, "error"))
        assert_catalog()
        if partial:
            assert all(
                _standard_cell(ui, variant) == (True, "known")
                for variant in ("", "A", "B")
            )
            assert ui.dialog.bom_estimator_decision.standard_only_refs == {"R1"}
            assert ui.dialog.bom_estimator_decision.classification_missing_refs == {
                "R2"
            }
        for _ in range(3):
            ui.controller.start_enrichment()
            ui.controller.recompute()
        assert not ui.pending_threads
        assert not ui.controller.assembly_lookup.pending
        assert _standard_cell(ui, "A", failed_id) == (None, "error")
        ui.controller.refresh()
        wait_until(
            ui.wx, lambda: _standard_cell(ui, "A", failed_id) == (None, "pending")
        )
        assert not ui.controller.assembly_lookup.errors
        assert ui.controller.assembly_lookup.pending == {failed_code}
        assert_catalog()
        ui.supplier.fetch_iter.side_effect = None
        ui.supplier.fetch_iter.return_value = iter([(failed_code, STANDARD_METADATA)])
        ui.run_worker()
        wait_until(ui.wx, lambda: _standard_cell(ui, "A", failed_id) == (True, "known"))
        assert_catalog()
        assert not ui.controller.assembly_lookup.pending
        assert not ui.dialog.bom_estimator_decision.classification_missing_refs
        assert ui.dialog.bom_estimator_decision.board_standard
        assert ui.controller.session.reliable

    window_ui.run(check)


def test_queued_classification_cannot_revive_a_closed_controller(
    window_ui: Any,
) -> None:
    """Already queued supplier results cannot publish into a closed controller."""

    def check(ui: Any) -> None:
        controller = ui.controller
        ui.supplier.fetch_iter.return_value = iter([("C1", STANDARD_METADATA)])
        ui.run_worker()
        controller.close()
        model, decision = controller.model, ui.dialog.bom_estimator_decision
        drained: list[bool] = []
        ui.wx.CallAfter(drained.append, True)
        wait_until(ui.wx, lambda: bool(drained))
        assert not controller.assembly_lookup.pending
        assert controller.model is model
        assert ui.dialog.bom_estimator_decision is decision
        assert not controller.view._mutations_enabled
        assert (
            ui.cache.assembly_rows(controller.session.snapshot, "A")[0][
                "component_product_type"
            ]
            is None
        )
        assert not ui.messages

    window_ui.run(check)


def test_reopened_dialog_shows_saved_classification_without_a_lookup(
    window_ui: Any,
) -> None:
    """Reopening keeps native assignments and the saved class, even offline."""

    def original(ui: Any) -> None:
        _complete(ui)
        _assert_classification(ui, True, "known")
        ui.supplier.fetch_iter.side_effect = RuntimeError("supplier unavailable")

    def reopened(ui: Any) -> None:
        _assert_classification(ui, True, "known")
        for variant in ("", "A", "B"):
            assert (
                ui.controller.session.snapshot.get("component-1", variant).lcsc == "C1"
            )
        assert not ui.pending_threads
        assert not ui.controller.assembly_lookup.pending

    with patch.object(
        window_ui.main.JLCPCBTools,
        "_get_enrichment_status_label",
        side_effect=AssertionError("Variant reopening used the ordinary enrichment UI"),
    ) as helper:
        window_ui.run(original, reopened)
        helper.assert_not_called()


def test_late_classification_keeps_reassigned_description_and_focus(
    window_ui: Any,
) -> None:
    """An older result cannot replace B's new assignment or description while A is output."""

    def check(ui: Any) -> None:
        ui.catalog.parts = {
            "C1": {"description": "Base resistor\n10 kΩ ±1%"},
            "C2": {"description": "Precision resistor, 22 kΩ ±0.1%"},
        }
        controller = ui.controller
        controller.refresh()
        assert controller.assembly_lookup.pending == {"C1"}
        assert len(ui.pending_threads) == 1
        controller._on_edit(focus(ui, "B", "lcsc"), "C2")
        ui.supplier.fetch_iter.return_value = iter([("C1", STANDARD_METADATA)])
        ui.run_worker()
        wait_until(ui.wx, lambda: _standard_cell(ui) == (True, "known"))
        assert controller.session.output_variant == "A"
        assert controller.view.selected_target.variant == "B"
        model = controller.model
        for variant in ("", "A", "B"):
            lcsc = "C2" if variant == "B" else "C1"
            tooltip = model.cell_tooltip(0, model.column_for(variant, "lcsc"))
            assert ui.catalog.parts[lcsc]["description"] in tooltip
            row = ui.cache.assembly_rows(controller.session.snapshot, variant)[0]
            assert (row["lcsc"], row["component_product_type"]) == (
                lcsc,
                None if lcsc == "C2" else 2,
            )
        assert ui.catalog.parts["C1"]["description"] not in tooltip
        assert not ui.messages

    window_ui.run(check)


def test_queued_supplier_results_report_invalidated_board_once_and_release_pending(
    window_ui: Any,
) -> None:
    """Three real queued callbacks after Save As report one error and release work."""
    for index in (2, 3):
        footprint = _SelectableFootprint(
            window_ui.board, f"component-{index}", f"R{index}"
        )
        footprint.SetField("LCSC", f"C{index}")
        window_ui.board.parts.append(footprint)

    def check(ui: Any) -> None:
        controller = ui.controller
        assert controller.assembly_lookup.pending == {"C1", "C2", "C3"}
        ui.supplier.fetch_iter.return_value = iter(
            (lcsc, STANDARD_METADATA) for lcsc in ("C1", "C2", "C3")
        )
        ui.run_worker()
        ui.board.GetFileName = lambda: str(ui.path / "renamed.kicad_pcb")
        with patch.object(controller, "_on_timer", wraps=controller._on_timer) as timer:
            ui.wx.CallAfter(controller._on_timer, None)
            wait_until(
                ui.wx,
                lambda: timer.called
                and not controller.assembly_lookup.pending
                and not controller.session.reliable,
            )
        assert len(ui.messages) == 1 and "Reopen JLCPCB Tools" in ui.messages[0]
        assert not controller.view._mutations_enabled
        assert not ui.dialog.generate_button.IsEnabled()
        controller.refresh(asked=True)
        assert len(ui.messages) == 2
        assert not controller.view._mutations_enabled

    window_ui.run(check)


def test_footprints_sharing_a_reference_open_with_their_own_supplier_facts(
    window_ui: Any,
) -> None:
    """Two REF** logos and a jack open the matrix; each shows its own part's facts."""
    board = window_ui.board
    for component, lcsc in (("component-2", "C2"), ("logo-1", ""), ("logo-2", "")):
        footprint = _SelectableFootprint(board, component, "REF**")
        footprint.SetField("LCSC", lcsc)
        if not lcsc:
            footprint.Pads = list
        board.parts.append(footprint)
    board.parts[0].SetField("Reference", "REF**")
    window_ui.supplier.fetch_iter.return_value = iter(
        [
            ("C1", {**STANDARD_METADATA, "component_product_type": 2}),
            ("C2", {**STANDARD_METADATA, "component_product_type": 0}),
        ]
    )

    def check(ui: Any) -> None:
        ui.run_worker()
        wait_until(ui.wx, lambda: _standard_cell(ui)[1] != "pending")
        assert {
            component: _standard_cell(ui, "A", component)
            for component in ("component-1", "component-2", "logo-1", "logo-2")
        } == {
            "component-1": (True, "known"),
            "component-2": (False, "known"),
            "logo-1": (None, "missing"),
            "logo-2": (None, "missing"),
        }
        # A reference has one price, so it shows only on the part it is for.
        assert [
            component
            for component in ("component-1", "component-2", "logo-1", "logo-2")
            if _price(ui, component) != (None, "")
        ] == ["component-2"]
        assert not ui.messages

    window_ui.run(check)


def test_a_panels_copies_each_show_their_references_price(window_ui: Any) -> None:
    """The price is known, so no copy says that it is unavailable."""
    window_ui.board.parts.append(
        _SelectableFootprint(window_ui.board, "component-2", "R1")
    )

    def check(ui: Any) -> None:
        ui.run_worker()
        wait_until(ui.wx, lambda: _standard_cell(ui)[1] != "pending")
        model = ui.controller.model
        for component in ("component-1", "component-2"):
            row, column = (
                model.row_for_component(component),
                model.column_for("A", "price"),
            )
            assert _price(ui, component) == (1.0, "$1.0000")
            assert model.get_display(row, column) != "?"
            assert "unavailable" not in model.cell_details(row, column).splitlines()[1]
        assert not ui.messages

    window_ui.run(check)


@pytest.mark.parametrize("reference", ["", " "])
def test_a_part_without_a_reference_is_not_in_the_estimate(
    window_ui: Any, reference: str
) -> None:
    """Generate leaves it out of both files, so it costs nothing."""
    unnamed = _SelectableFootprint(window_ui.board, "component-2", reference)

    def summary(ui: Any) -> str:
        return ui.dialog.bom_widget.summary_label.GetLabel()

    def check(ui: Any) -> None:
        _complete(ui)
        alone = summary(ui)
        ui.board.parts.append(unnamed)
        ui.controller.refresh(asked=True)
        assert _standard_cell(ui, "A", "component-2") == (True, "known")
        assert summary(ui) == alone
        assert not ui.messages

    window_ui.run(check)


@pytest.mark.parametrize("logo", ["a-logo", "z-logo"])
def test_a_logo_sharing_a_parts_reference_leaves_its_estimate_alone(
    window_ui: Any, logo: str
) -> None:
    """A bottom logo with a top part's reference adds no side and hides no price."""
    footprint = _SelectableFootprint(window_ui.board, logo, "R1")
    footprint.SetField("LCSC", "")
    footprint.IsFlipped = lambda: True
    footprint.Pads = list

    def estimate(ui: Any) -> tuple[Any, ...]:
        decision = ui.dialog.bom_estimator_decision
        return (
            _price(ui, "component-1"),
            decision.top_refs,
            decision.bottom_refs,
            ui.dialog.bom_widget.summary_label.GetLabel(),
        )

    def check(ui: Any) -> None:
        ui.run_worker()
        wait_until(ui.wx, lambda: _standard_cell(ui)[1] != "pending")
        alone = estimate(ui)
        assert alone[:3] == ((0.5, "$0.5000"), {"R1"}, set())
        ui.board.parts.append(footprint)
        ui.controller.refresh(asked=True)
        assert estimate(ui) == alone
        assert _price(ui, logo) == (None, "")
        assert not ui.messages

    window_ui.run(check)

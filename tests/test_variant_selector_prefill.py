"""A board with design variants opens the selector the way the main window does.

With variants defined, the main window hands selection to the variant matrix,
which assembles its own prefill from the focused variant's value and fields.
Both paths must produce the same searches, or a board gains variants and its
searches quietly stop finding parts.
"""

from types import SimpleNamespace
from typing import Any, Optional

import pytest

from .native_window_support import _SelectableFootprint, focus, window_ui
from .native_wx_support import pump

__all__ = ["window_ui"]
pytestmark = pytest.mark.native_wx


def _name_every_search(ui: Any) -> None:
    """Make each search find the fixture's part, with the searched text as its MPN."""
    (row,) = ui.catalog._search({})
    fields = ui.selector_module.DB_FIELDS
    ui.catalog.search.side_effect = lambda parameters: [
        tuple(
            parameters["keyword"] if field == "MFR.Part" else value
            for field, value in zip(fields, row)
        )
    ]


@pytest.mark.parametrize("variant", ["", "A"], ids=["default", "named"])
@pytest.mark.parametrize(
    ("reference", "footprint", "value", "expected"),
    [
        pytest.param(
            "C1",
            "Capacitor_SMD:C_0603_1608Metric",
            "0.1uf",
            "100nF 0603",
            id="capacitor",
        ),
        pytest.param(
            "R1",
            "Resistor_SMD:R_0603_1608Metric",
            "4k7",
            "4.7kΩ 0603",
            id="rkm-resistor",
        ),
        pytest.param(
            "R1",
            "Resistor_SMD:R_0603_1608Metric",
            "100Ω",
            "100Ω 0603",
            id="unit-already-spelled",
        ),
    ],
)
def test_variant_selector_prefills_the_catalog_spelling(
    window_ui: Any,
    variant: str,
    reference: str,
    footprint: str,
    value: str,
    expected: str,
) -> None:
    def check(ui: Any) -> None:
        """Open the selector from the main window on the focused variant's value."""
        part = ui.board.parts[0]
        part.fields["Reference"] = reference
        part.GetFPIDAsString = lambda: footprint
        if variant:
            # The base keeps the fixture's own value, so reading Default by
            # mistake would search for it and fail loudly.
            part.AddVariant(variant).SetFieldValue("Value", value)
        else:
            part.fields["Value"] = value
        ui.controller.refresh()
        focus(ui, variant)

        ui.dialog.select_part()

        selector = ui.dialog._part_selector
        assert selector.parts == {reference: expected}
        assert selector.keyword.GetValue() == expected
        assert not ui.messages

    window_ui.run(check)


@pytest.mark.parametrize(
    ("variant", "override", "expected"),
    [
        pytest.param("", None, "LM358DR", id="default"),
        pytest.param("A", None, "LM358DR", id="inherited"),
        pytest.param("A", "LM358DT", "LM358DT", id="overridden"),
        pytest.param("A", "", "10kΩ", id="emptied"),
    ],
)
def test_variant_selector_opens_on_the_variants_own_mpn(
    window_ui: Any, variant: str, override: Optional[str], expected: str
) -> None:
    """A variant's MPN override wins, even an empty one; else Default's shows."""

    def check(ui: Any) -> None:
        part = ui.board.parts[0]
        part.fields["MPN"] = "LM358DR"
        if override is not None:
            part.AddVariant("A").SetFieldValue("MPN", override)
        ui.controller.refresh()
        focus(ui, variant)
        _name_every_search(ui)
        ui.catalog.search.reset_mock()

        ui.dialog.select_part()

        selector = ui.dialog._part_selector
        searched = [
            call.args[0]["keyword"] for call in ui.catalog.search.call_args_list
        ]
        assert selector.parts == {"R1": "10kΩ"}
        assert searched == [expected]
        assert selector.keyword.GetValue() == expected
        assert not selector.prefill_note.IsShown()
        assert not ui.messages

    window_ui.run(check)


def test_variant_selector_uses_an_mpn_only_when_every_component_shares_it(
    window_ui: Any,
) -> None:
    """Retargeting from variant B to A drops an MPN that one component overrides."""
    window_ui.board.parts.append(
        _SelectableFootprint(window_ui.board, "component-2", "R2")
    )

    def check(ui: Any) -> None:
        first, second = ui.board.parts
        first.fields["MPN"] = second.fields["MPN"] = "LM358DR"
        second.AddVariant("A").SetFieldValue("MPN", "LM358DT")
        ui.controller.refresh()
        _name_every_search(ui)
        opened = []
        for variant in ("B", "A"):
            ui.controller.view.select_components(
                ("component-1", "component-2"), variant, "lcsc"
            )
            pump(ui.wx)
            ui.dialog.select_part()
            selector = ui.dialog._part_selector
            opened.append((selector.parts, selector.keyword.GetValue()))
        assert opened == [
            ({"R1": "10kΩ", "R2": "10kΩ"}, "LM358DR"),
            ({"R1": "10kΩ", "R2": "10kΩ"}, "10kΩ"),
        ]
        assert not ui.messages

    window_ui.run(check)


def test_a_component_gone_from_the_board_leaves_the_open_selector_assigning(
    window_ui: Any,
) -> None:
    """Select part on a deleted component reports it and keeps the open selector's target."""
    window_ui.board.parts.append(
        _SelectableFootprint(window_ui.board, "component-2", "R2")
    )

    def check(ui: Any) -> None:
        ui.controller.refresh()
        focus(ui, "A")
        ui.dialog.select_part()
        selector = ui.dialog._part_selector
        context = selector.assignment_context
        ui.board.parts.pop()
        ui.controller.view.select_components(("component-2",), "A", "lcsc")
        pump(ui.wx)

        ui.dialog.select_part()

        assert len(ui.messages) == 1
        assert ui.dialog._part_selector is selector
        assert selector.assignment_context is context
        ui.controller.assign_parts(
            SimpleNamespace(assignment_context=context, lcsc="C999")
        )
        assert (
            ui.controller.session.adapter.snapshot().get("component-1", "A").lcsc
            == "C999"
        )
        assert len(ui.messages) == 1

    window_ui.run(check)

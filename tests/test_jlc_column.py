"""The parts list's JLC column shows, sorts and explains the footprint check's sign."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace

import pytest

from jlcfootprint import presentation as signs

from .stock_test_support import board_row, stock_modules
from .test_stock_model_revision import CellAttr


@pytest.fixture
def listed() -> Iterator[SimpleNamespace]:
    """Fill the list's model with a part in each of four states, and one without a sign."""
    with stock_modules() as modules:
        model = modules.datamodel.PartListDataModel(1.0)
        shown = {
            "R1": signs.GOOD._replace(help="fits"),
            "R2": signs.WRONG._replace(help="does not fit"),
            "R3": signs.BLANK,
            "R4": signs.WAITING,
        }

        def entries(*names: str) -> list[tuple[list, dict, bool]]:
            return [
                (board_row(name, "1"), {"key": name}, False)
                for name in names or [*shown, "R5"]
            ]

        model.ReplaceAll(entries(), shown)
        model.notifications.clear()
        yield SimpleNamespace(
            modules=modules,
            model=model,
            shown=shown,
            entries=entries,
            column=model.columns["JLC_COL"],
        )


def _glyphs(listed: SimpleNamespace) -> list[str]:
    """Return what each row shows in the column."""
    return [listed.model.GetValue(row, listed.column) for row in listed.model.data]


def test_the_column_shows_each_parts_sign(listed: SimpleNamespace) -> None:
    """The cell is text the user can't edit, empty where there is nothing to say."""
    model, column = listed.model, listed.column
    assert _glyphs(listed) == ["✓", "✗", "", "◷", ""]
    assert model.GetColumnType(column) == "string"
    assert model.GetColumnCount() == column + 1
    assert [model.HasValue(row, column) for row in model.data] == [
        True,
        True,
        False,
        True,
        False,
    ]
    assert model.SetValue("x", model.data[0], column) is False
    assert [model.get_sign_help(row) for row in model.data] == [
        "fits",
        "does not fit",
        "",
        "",
        "",
    ]


@pytest.mark.parametrize("ascending", [True, False])
def test_the_column_sorts_by_what_needs_a_look(
    listed: SimpleNamespace, ascending: bool
) -> None:
    """The misfit is first, then the part still waiting, the good one and the rest."""
    model = listed.model
    ranks = {
        row[0]: sum(
            model.Compare(row, other, listed.column, ascending) > 0
            for other in model.data
        )
        for row in model.data
    }
    order = sorted(ranks, key=ranks.__getitem__)
    signed = [name for name in order if name not in ("R3", "R5")]
    assert signed == (["R2", "R4", "R1"] if ascending else ["R1", "R4", "R2"])
    assert set(order[3:] if ascending else order[:2]) == {"R3", "R5"}


def test_each_tone_has_a_colour_on_both_backgrounds(listed: SimpleNamespace) -> None:
    """Only the sign is coloured, never its background, and a blank cell keeps its own."""
    model = listed.model
    settings = listed.modules.wx.SystemSettings
    tones = [signs.WRONG, signs.CAUTION, signs.UNKNOWN, signs.GOOD, signs.OVERRIDE]
    for luminance in (0.1, 0.9):
        settings.GetColour = lambda _key, value=luminance: SimpleNamespace(
            GetLuminance=lambda: value
        )
        colours = []
        for sign in tones:
            model.set_correction("R1", "0", sign)
            attr = CellAttr()
            assert model.GetAttr(model.data[0], listed.column, attr)
            assert attr.bold
            assert attr.background is None
            colours.append(attr.colour)
        assert len(set(colours)) == len(tones)
        assert all((sum(colour) > 382) is (luminance < 0.5) for colour in colours)
    attr = CellAttr()
    assert not model.GetAttr(model.data[2], listed.column, attr)
    assert (attr.colour, attr.bold) == (None, False)


def test_a_new_sign_repaints_its_whole_row(listed: SimpleNamespace) -> None:
    """Naming one cell would name the wrong one on macOS, which counts displayed columns."""
    model = listed.model
    model.set_correction("R4", "180°", signs.GOOD)
    model.set_correction("R9", "180°", signs.GOOD)
    assert _glyphs(listed) == ["✓", "✗", "", "✓", ""]
    assert model.notifications == [("changed", (model.data[3],))]


def test_a_refill_in_place_repaints_only_rows_with_another_sign(
    listed: SimpleNamespace,
) -> None:
    """A hover text that changed counts too: it says how the part is placed."""
    model = listed.model
    model.ReplaceAll(listed.entries(), listed.shown)
    assert model.notifications == []

    shown = {
        **listed.shown,
        "R2": signs.WRONG._replace(help="another reason"),
        "R4": signs.GOOD,
    }
    model.ReplaceAll(listed.entries(), shown)
    assert model.notifications == [
        ("changed", (model.data[1],)),
        ("changed", (model.data[3],)),
    ]
    assert _glyphs(listed) == ["✓", "✗", "", "✓", ""]


def test_a_refill_without_signs_leaves_none(listed: SimpleNamespace) -> None:
    """Turning the check off, or listing other parts, keeps no old verdict."""
    model = listed.model
    model.ReplaceAll(listed.entries())
    assert _glyphs(listed) == [""] * 5
    model.ReplaceAll(listed.entries(), listed.shown)
    model.ReplaceAll(listed.entries("R1", "R2"))
    assert _glyphs(listed) == [""] * 2


def test_rows_that_share_a_reference_have_a_sign_each(listed: SimpleNamespace) -> None:
    """JLC's footprint can fit one of them only, and a refill can swap them."""
    model = listed.model

    def entries(*keys: str) -> list[tuple[list, dict, bool]]:
        return [(board_row("R1", "1"), {"key": key}, False) for key in keys]

    shown = {"one": signs.WAITING, "other": signs.WRONG}
    model.ReplaceAll(entries("one", "other"), shown)
    assert _glyphs(listed) == ["◷", "✗"]
    model.set_correction("one", "0°", signs.GOOD)
    assert _glyphs(listed) == ["✓", "✗"]

    model.notifications.clear()
    model.ReplaceAll(entries("other", "one"), {**shown, "one": signs.GOOD})
    assert _glyphs(listed) == ["✗", "✓"]
    assert model.notifications == [("changed", (row,)) for row in model.data]
    assert [model.get_key(row) for row in model.data] == ["other", "one"]

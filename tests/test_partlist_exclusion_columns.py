"""The parts list's BOM and POS cells: checkboxes that show what the board holds."""

import pytest

from .test_standard_only_indicator import PartListDataModel, _row


def test_a_row_shows_the_exclusions_it_is_given() -> None:
    """Each column is ticked while its own flag is off, whatever it showed before."""
    model = PartListDataModel(scale_factor=1.0)
    model.AddEntry(_row("R1"))
    (row,) = model.data
    columns = model.columns

    for bom, pos in [(True, False), (False, True), (True, True), (False, False)]:
        model.set_bom_pos(row, exclude_from_bom=bom, exclude_from_pos=pos)
        assert model.GetValue(row, columns["BOM_COL"]) is not bom
        assert model.GetValue(row, columns["POS_COL"]) is not pos


@pytest.mark.parametrize("name", ["BOM_COL", "POS_COL"])
def test_a_click_is_reported_and_the_cell_waits_for_the_board(name: str) -> None:
    """The model names the row, the column and the new state, and changes nothing."""
    model = PartListDataModel(scale_factor=1.0)
    model.AddEntry(_row("R1"))
    (row,) = model.data
    column = model.columns[name]
    before = model.GetValue(row, column)
    assert model.SetValue(not before, row, column) is False

    clicks = []
    model.on_inclusion_click = lambda *click: clicks.append(click)
    assert model.SetValue(not before, row, column) is False

    assert clicks == [(row, column, not before)]
    assert model.GetValue(row, column) is before

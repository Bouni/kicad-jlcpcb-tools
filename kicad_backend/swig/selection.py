"""Select footprints in the PCB editor."""

from collections.abc import Iterable
from typing import Any

from .read import targets


def select_footprints(board: Any, pcbnew: Any, keys: Iterable[str]) -> None:
    """Select the footprints with these keys, and deselect everything else.

    KiCad lists what the user selected, which can be a track or a text. A
    footprint this has selected only has the flag, and isn't in that list.
    """
    chosen = [footprint for footprint, _count in targets(board, keys).values()]
    selection = pcbnew.GetCurrentSelection()
    # Iterating casts each item, which fails for a footprint's text from KiCad 8 on.
    selected = [selection[index] for index in range(len(selection))]
    selected += [fp for fp in board.GetFootprints() if fp.IsSelected()]
    for item in selected:
        item.ClearSelected()
    for footprint in chosen:
        footprint.SetSelected()
    pcbnew.Refresh()

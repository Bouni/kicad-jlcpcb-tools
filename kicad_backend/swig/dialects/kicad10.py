"""KiCad 10: the same footprint fields as KiCad 9; groups moved into EDA_GROUP."""

from typing import Any

from .base import Dialect


class KiCad10(Dialect):
    """KiCad 10's footprints."""

    major = 10
    builtin_fields = ("Reference", "Value", "Datasheet", "Description")
    holds_dnp = True
    keeps_repeated_fields = True
    shows_fields = True
    sorts_fields = False
    footprint_shape_class = "PCB_SHAPE"
    padstacks = True

    def group_board_item(self, pcbnew: Any, group: Any) -> Any:
        """Reach the BOARD_ITEM behind the EDA_GROUP that GetParentGroup() gives.

        EDA_GROUP is a mixin with no BOARD_ITEM base in the bindings, so the
        item is reached through its EDA_ITEM.
        """
        return pcbnew.Cast_to_BOARD_ITEM(group.AsEdaItem())

"""KiCad 10: KiCad 9's footprint fields, design variants, groups in EDA_GROUP."""

from typing import Any

from ...guards import Check, unguarded
from .base import Dialect


class KiCad10(Dialect):
    """KiCad 10's footprints."""

    major = 10
    builtin_fields = ("Reference", "Value", "Datasheet", "Description")
    holds_dnp = True
    dnp_bit = 0x40
    keeps_repeated_fields = True
    shows_fields = True
    sorts_fields = False
    footprint_shape_class = "PCB_SHAPE"
    padstacks = True
    holds_variants = True
    layer_plots = True

    def group_board_item(
        self, pcbnew: Any, group: Any, check: Check = unguarded
    ) -> Any:
        """Reach the BOARD_ITEM behind the EDA_GROUP that GetParentGroup() gives.

        EDA_GROUP is a mixin with no BOARD_ITEM base in the bindings, so the
        item is reached through its EDA_ITEM.
        """
        return check(pcbnew.Cast_to_BOARD_ITEM(check(group.AsEdaItem())))

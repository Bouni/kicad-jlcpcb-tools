"""KiCad 8: a built-in Footprint field."""

from .base import Dialect


class KiCad8(Dialect):
    """KiCad 8's footprints."""

    major = 8
    builtin_fields = ("Reference", "Value", "Footprint", "Datasheet", "Description")
    holds_dnp = True
    dnp_bit = 0x100
    keeps_repeated_fields = True
    shows_fields = True
    sorts_fields = False
    footprint_shape_class = "PCB_SHAPE"
    padstacks = False
    holds_variants = False
    layer_plots = False

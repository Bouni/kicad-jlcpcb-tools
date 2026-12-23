"""KiCad 9: the built-in fields no longer include Footprint."""

from .base import Dialect


class KiCad9(Dialect):
    """KiCad 9's footprints."""

    major = 9
    builtin_fields = ("Reference", "Value", "Datasheet", "Description")
    holds_dnp = True
    dnp_bit = 0x100
    keeps_repeated_fields = True
    shows_fields = True
    sorts_fields = False
    footprint_shape_class = "PCB_SHAPE"
    padstacks = True
    holds_variants = False
    layer_plots = False

"""Reach the readers in kicad_backend.swig that still take a live board or pcbnew.

The plugin loads impedance as a subpackage, and the standalone impedance
tools load it on its own, so where kicad_backend is found depends on how
impedance was loaded. The other impedance modules import these from here.
"""

if "." in __package__:
    from ..kicad_backend.swig.board_items import (
        collection_items,
        container_items,
        generator_items,
        has_collection,
    )
    from ..kicad_backend.swig.net_classes import read_coupled_nets, read_net_classes
    from ..kicad_backend.swig.read import board_identity
    from ..kicad_backend.swig.settings import settings_dir
else:
    # Standalone impedance tools import without the plugin package bootstrap.
    from kicad_backend.swig.board_items import (
        collection_items,
        container_items,
        generator_items,
        has_collection,
    )
    from kicad_backend.swig.net_classes import read_coupled_nets, read_net_classes
    from kicad_backend.swig.read import board_identity
    from kicad_backend.swig.settings import settings_dir

__all__ = [
    "board_identity",
    "collection_items",
    "container_items",
    "generator_items",
    "has_collection",
    "read_coupled_nets",
    "read_net_classes",
    "settings_dir",
]

"""Reach the board-collection readers in kicad_backend.swig.board_items.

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
else:
    # Standalone impedance tools import without the plugin package bootstrap.
    from kicad_backend.swig.board_items import (
        collection_items,
        container_items,
        generator_items,
        has_collection,
    )

__all__ = ["collection_items", "container_items", "generator_items", "has_collection"]

"""Reach the readers in kicad_backend.swig that still take a live board or pcbnew.

The plugin loads impedance as a subpackage, and the standalone impedance
tools load it on its own, so where kicad_backend is found depends on how
impedance was loaded. The other impedance modules import these from here.
"""

if "." in __package__:
    from ..kicad_backend.swig.board_items import collection_items
    from ..kicad_backend.swig.copper import copper_layers
    from ..kicad_backend.swig.detached import (
        BoardCopyError,
        NativeBoardOwner,
        empty_board,
        load_document,
        native_io,
        record_tokens,
    )
    from ..kicad_backend.swig.settings import settings_dir
    from ..kicad_backend.swig.text_context import (
        apply_text_context,
        resolve_text_context,
    )
else:
    # Standalone impedance tools import without the plugin package bootstrap.
    from kicad_backend.swig.board_items import collection_items
    from kicad_backend.swig.copper import copper_layers
    from kicad_backend.swig.detached import (
        BoardCopyError,
        NativeBoardOwner,
        empty_board,
        load_document,
        native_io,
        record_tokens,
    )
    from kicad_backend.swig.settings import settings_dir
    from kicad_backend.swig.text_context import apply_text_context, resolve_text_context

__all__ = [
    "BoardCopyError",
    "NativeBoardOwner",
    "apply_text_context",
    "collection_items",
    "copper_layers",
    "empty_board",
    "load_document",
    "native_io",
    "record_tokens",
    "resolve_text_context",
    "settings_dir",
]

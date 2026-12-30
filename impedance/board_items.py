"""Reach the readers in kicad_backend.swig that still take a live board or pcbnew.

The plugin loads impedance as a subpackage, and the standalone impedance
tools load it on its own, so where kicad_backend is found depends on how
impedance was loaded. The other impedance modules import these from here.
"""

if "." in __package__:
    from ..kicad_backend import BackendError
    from ..kicad_backend.swig.board_items import (
        collection_items,
        generator_items,
        has_collection,
    )
    from ..kicad_backend.swig.context_records import (
        read_context_records,
        settings_records,
    )
    from ..kicad_backend.swig.detached import (
        BoardCopyError,
        NativeBoardOwner,
        empty_board,
        load_document,
        native_io,
        record_tokens,
    )
    from ..kicad_backend.swig.net_classes import read_coupled_nets, read_net_classes
    from ..kicad_backend.swig.read import board_identity
    from ..kicad_backend.swig.settings import settings_dir
    from ..kicad_backend.swig.text_context import (
        apply_text_context,
        resolve_text_context,
        text_context_records,
    )
else:
    # Standalone impedance tools import without the plugin package bootstrap.
    from kicad_backend import BackendError
    from kicad_backend.swig.board_items import (
        collection_items,
        generator_items,
        has_collection,
    )
    from kicad_backend.swig.context_records import (
        read_context_records,
        settings_records,
    )
    from kicad_backend.swig.detached import (
        BoardCopyError,
        NativeBoardOwner,
        empty_board,
        load_document,
        native_io,
        record_tokens,
    )
    from kicad_backend.swig.net_classes import read_coupled_nets, read_net_classes
    from kicad_backend.swig.read import board_identity
    from kicad_backend.swig.settings import settings_dir
    from kicad_backend.swig.text_context import (
        apply_text_context,
        resolve_text_context,
        text_context_records,
    )

__all__ = [
    "BackendError",
    "BoardCopyError",
    "NativeBoardOwner",
    "apply_text_context",
    "board_identity",
    "collection_items",
    "empty_board",
    "generator_items",
    "has_collection",
    "load_document",
    "native_io",
    "read_context_records",
    "read_coupled_nets",
    "read_net_classes",
    "record_tokens",
    "resolve_text_context",
    "settings_dir",
    "settings_records",
    "text_context_records",
]

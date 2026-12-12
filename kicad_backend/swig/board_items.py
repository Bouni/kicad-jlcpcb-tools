"""Read a board's item collections as live SWIG items, for code outside the backend.

Impedance review and the main window still work on live items, which the
backend's records do not hold yet. This module is the one place that knows
how KiCad's bindings hand those collections out, so the IPC backend replaces
these readers in one place.
"""

from typing import Any

# BOARD.GetTracks() and GetDrawings() list() their raw container, whose
# iterator fails on SWIG 4.5; reading the raw container avoids that.
_RAW_COLLECTION = {
    "GetTracks": "Tracks",
    "GetDrawings": "Drawings",
}


def container_items(container: Any) -> tuple[Any, ...]:
    """Read a pcbnew container, falling back to indexing when SWIG 4.5 lacks next().

    KiCad's own iterator casts each item to its concrete class; indexing does
    not, so the fallback casts each item the same way.
    """
    try:
        return tuple(container)
    except AttributeError:
        items = []
        for index in range(len(container)):
            item = container[index]
            cast = getattr(item, "Cast", None)
            items.append(cast() if callable(cast) else item)
        return tuple(items)


def has_collection(board: Any, method: str) -> bool:
    """Return whether the board has a getter for the collection ``method`` names."""
    raw_name = _RAW_COLLECTION.get(method)
    if raw_name and callable(getattr(board, raw_name, None)):
        return True
    return callable(getattr(board, method, None))


def collection_items(board: Any, method: str) -> tuple[Any, ...]:
    """Read the collection ``method`` names, such as GetTracks or Zones."""
    raw_name = _RAW_COLLECTION.get(method)
    if raw_name:
        raw_getter = getattr(board, raw_name, None)
        if callable(raw_getter):
            return container_items(raw_getter())
    return container_items(getattr(board, method)())

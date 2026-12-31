"""Read a board's item collections as live SWIG items, for code outside the backend.

Impedance review and the main window still work on live items, which the
backend's records do not hold yet. This module is the one place that knows
how KiCad's bindings hand those collections out, so the IPC backend replaces
these readers in one place.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..guards import each, unguarded
from .dialects import select

# These list() their raw container, which no check can stop halfway, and the
# iterator of the first two fails on SWIG 4.5; reading the raw container avoids
# both.
_RAW_COLLECTION = {
    "GetTracks": "Tracks",
    "GetDrawings": "Drawings",
    "GetFootprints": "Footprints",
}

# Every collection whose items can sit in a group. The tuning tool makes tracks
# a pattern's members, so a scan that reaches every generator usually stops in
# the first.
_MEMBER_COLLECTIONS = ("GetTracks", "GetDrawings", "Groups", "GetFootprints", "Zones")


def container_items(
    container: Any, check: Callable[[], None] = unguarded
) -> tuple[Any, ...]:
    """Read a pcbnew container, falling back to indexing when SWIG 4.5 lacks next().

    KiCad's own iterator casts each item to its concrete class; indexing does
    not, so the fallback casts each item the same way. Both ask KiCad about each
    item in turn, so ``check`` is called around every one.
    """
    try:
        return tuple(each(container, check))
    except AttributeError:
        check()
    items = []
    for index in each(range(len(container)), check):
        item = container[index]
        check()
        cast = getattr(item, "Cast", None)
        items.append(cast() if callable(cast) else item)
    return tuple(items)


def has_collection(board: Any, method: str) -> bool:
    """Return whether the board has a getter for the collection ``method`` names."""
    raw_name = _RAW_COLLECTION.get(method)
    if raw_name and callable(getattr(board, raw_name, None)):
        return True
    return callable(getattr(board, method, None))


def collection_items(
    board: Any, method: str, check: Callable[[], None] = unguarded
) -> tuple[Any, ...]:
    """Read the collection ``method`` names, such as GetTracks or Zones.

    Generators are read with generator_items: the list KiCad hands out holds
    pointers no other call accepts.
    """
    if method == "Generators":
        raise ValueError("Read the board's generators with generator_items")
    raw_name = _RAW_COLLECTION.get(method)
    if raw_name:
        raw_getter = getattr(board, raw_name, None)
        if callable(raw_getter):
            return container_items(raw_getter(), check)
    return container_items(getattr(board, method)(), check)


@dataclass(frozen=True)
class GeneratorItems:
    """The board's generators as BOARD_ITEMs, and how many could not be reached.

    ``items`` are ordered by UUID. A generator that holds none of the board's
    tracks, drawings, groups, footprints or zones, at any depth, cannot be
    reached; ``unreached`` counts those.
    """

    items: tuple[Any, ...]
    unreached: int


def generator_items(
    board: Any, pcbnew: Any, check: Callable[[], None] = unguarded
) -> GeneratorItems:
    """Read the board's generators, such as tuning patterns, as BOARD_ITEMs.

    KiCad's bindings have no class for PCB_GENERATOR (KiCad 8 to 10), so
    BOARD.Generators() hands out bare pointers, which every call that takes a
    BOARD_ITEM refuses. Each item in a generator names it as its parent group,
    so the generators are reached through their members, in the form the
    dialect knows. A generator can hold a group, or another generator, over
    its items, so each member's chain of groups is climbed to the top. KiCad 7
    has no generators. Where the listed items already
    are BOARD_ITEMs, as bindings that wrap PCB_GENERATOR would give, they are
    used as listed.
    """
    if not has_collection(board, "Generators"):
        return GeneratorItems((), 0)
    listed = container_items(board.Generators(), check)
    if all(isinstance(item, pcbnew.BOARD_ITEM) for item in listed):
        return GeneratorItems(listed, 0)
    dialect = select(pcbnew)
    generator_type = int(pcbnew.PCB_GENERATOR_T)
    # Read lazily: the scan stops once every listed generator is reached.
    members = (
        member
        for method in _MEMBER_COLLECTIONS
        if has_collection(board, method)
        for member in each(collection_items(board, method, check), check)
    )
    reached: dict[str, Any] = {}
    climbed: set[str] = set()
    for member in members:
        group = member.GetParentGroup()
        while group is not None:
            check()
            item = dialect.group_board_item(pcbnew, group)
            uuid = str(item.m_Uuid.AsString())
            # Members of one group share the climb above it.
            if uuid in climbed:
                break
            climbed.add(uuid)
            if int(item.Type()) == generator_type:
                reached[uuid] = item
            group = item.GetParentGroup()
        if len(reached) == len(listed):
            break
    items = tuple(reached[uuid] for uuid in sorted(reached))
    return GeneratorItems(items, max(len(listed) - len(items), 0))

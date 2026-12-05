"""Share the native capture-layer policy without importing plotting machinery."""

from collections.abc import Iterable
import re
from typing import Any, Optional

NONCOPPER_CONTEXT_LAYERS = ("B.SilkS", "F.SilkS", "Edge.Cuts")
CONTEXT_POLICY_VERSION = 1
_RAW_BOARD_COLLECTION = {
    "GetTracks": "Tracks",
    "GetDrawings": "Drawings",
}
_COPPER_LAYER = re.compile(r"(?:F|B|In(?:[1-9]|[12]\d|30))\.Cu\Z")
_NONPLOTTED_LAYER = re.compile(
    r"(?:[FB]\.(?:Adhes|Paste|Mask|CrtYd|Fab)|"
    r"(?:Dwgs|Cmts|Eco[12])\.User|User\.(?:[1-9]|[1-3]\d|4[0-5])|"
    r"Margin|Rescue)\Z"
)


def layer_is_context(name: str, copper_names: Optional[Iterable[str]] = None) -> bool:
    """Omit known unplotted layers; retain unfamiliar native layer semantics."""
    if name in NONCOPPER_CONTEXT_LAYERS:
        return True
    if _COPPER_LAYER.fullmatch(name):
        return copper_names is None or name in copper_names
    if name in {"*.Cu", "F&B.Cu"}:
        return True
    return _NONPLOTTED_LAYER.fullmatch(name) is None


def item_is_context(
    item: Any, pcbnew_module: Any, copper_names: Optional[Iterable[str]] = None
) -> bool:
    """Classify typed native text by canonical layer, never a custom board label.

    LSET.Name matches the native serialized layer tokens. LayerName returns
    display strings such as F.Courtyard and User.Drawings; the fallback retains
    unfamiliar names. Missing APIs are not evidence that an item is safe to omit.
    """
    getter = getattr(item, "GetLayer", None)
    canonical = getattr(getattr(pcbnew_module, "LSET", None), "Name", None)
    if not callable(canonical):
        canonical = getattr(pcbnew_module, "LayerName", None)
    if not callable(getter) or not callable(canonical):
        return True
    return layer_is_context(str(canonical(getter())), copper_names)


def swig_container_items(container: Any) -> tuple[Any, ...]:
    """Iterate a pcbnew container, falling back to indexing when SWIG 4.5 lacks next()."""
    # Keep in step with footprint_helpers.iter_board_items (duplicated so impedance imports standalone).
    try:
        return tuple(container)
    except AttributeError:
        items = []
        for index in range(len(container)):
            item = container[index]
            cast = getattr(item, "Cast", None)
            items.append(cast() if callable(cast) else item)
        return tuple(items)


def has_board_collection(board: Any, method: str) -> bool:
    """Return whether board exposes a readable collection getter for method."""
    raw_name = _RAW_BOARD_COLLECTION.get(method)
    if raw_name and callable(getattr(board, raw_name, None)):
        return True
    return callable(getattr(board, method, None))


def board_collection_items(board: Any, method: str) -> tuple[Any, ...]:
    """Read a board collection without invoking broken SWIG 4.5 SwigPyIterator.next()."""
    raw_name = _RAW_BOARD_COLLECTION.get(method)
    if raw_name:
        raw_getter = getattr(board, raw_name, None)
        if callable(raw_getter):
            return swig_container_items(raw_getter())
    return swig_container_items(getattr(board, method)())

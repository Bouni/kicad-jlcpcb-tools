"""Share the native capture-layer policy without importing plotting machinery."""

from collections.abc import Iterable, Iterator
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
_GENERATOR_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\Z")


class GeneratorReadError(RuntimeError):
    """Refuse incomplete generator context rather than approving stale evidence."""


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


def _record_spans(
    tokens: list[str], start: int, stop: int
) -> Iterator[tuple[int, int]]:
    """Walk complete direct child records without interpreting quoted contents."""
    while start < stop:
        if tokens[start] != "(" or tokens[start + 1] in {"(", ")"}:
            raise GeneratorReadError("KiCad returned malformed generator context.")
        depth, end = 1, start + 1
        while depth and end + 1 < stop:
            end += 1
            depth += (tokens[end] == "(") - (tokens[end] == ")")
        if depth:
            raise GeneratorReadError("KiCad returned incomplete generator context.")
        yield start, end + 1
        start = end + 1


def _generator_ids(document: str) -> tuple[str, ...]:
    """Validate the complete native board body and read only generated UUIDs."""
    # board_copy imports this module; defer the reverse dependency until use.
    from .board_copy import _record_tokens

    tokens = _record_tokens("(generator_context " + document + ")", "generator_context")
    identifiers: list[str] = []
    headers: set[str] = set()
    for start, stop in _record_spans(tokens, 2, len(tokens) - 1):
        name = tokens[start + 1]
        headers.add(name)
        if name != "generated":
            continue
        values = []
        for child, end in _record_spans(tokens, start + 2, stop - 1):
            if tokens[child + 1] == "uuid":
                if end - child != 4:
                    raise GeneratorReadError(
                        "KiCad returned an invalid generator UUID."
                    )
                values.append(tokens[child + 2])
        if len(values) != 1:
            raise GeneratorReadError(
                "KiCad returned a missing or duplicate generator UUID."
            )
        identifier = values[0]
        if identifier.startswith('"') and identifier.endswith('"'):
            identifier = identifier[1:-1]
        if _GENERATOR_UUID.fullmatch(identifier) is None:
            raise GeneratorReadError("KiCad returned an invalid generator UUID.")
        identifier = identifier.lower()
        if identifier in identifiers:
            raise GeneratorReadError("KiCad returned duplicate generator UUIDs.")
        identifiers.append(identifier)
    if not {"general", "layers", "setup"}.issubset(headers):
        raise GeneratorReadError("KiCad returned incomplete generator board context.")
    return tuple(identifiers)


def _serialized_generator_ids(board: Any, pcbnew_module: Any) -> tuple[str, ...]:
    """Discover opaque generators using const formatting with a detached context."""
    from .board_copy import _copy_settings, empty_board

    with empty_board(pcbnew_module) as shadow:
        _copy_settings(board, shadow)
        formatter = pcbnew_module.PCB_IO_KICAD_SEXPR()
        try:
            # Format(board) needs m_board for layers. Initialize it with a shadow:
            # FormatBoardToFormatter mutates embedded fonts and must never receive
            # the live source. It also clears m_out, so install a fresh output.
            header = pcbnew_module.STRING_FORMATTER()
            formatter.FormatBoardToFormatter(header, shadow)
            output = pcbnew_module.STRING_FORMATTER()
            formatter.SetOutputFormatter(output)
            formatter.Format(board)
            return _generator_ids(str(output.GetString()))
        finally:
            # The formatter borrows both the output and shadow native pointers.
            # Destroy it before either dependency can leave this scope.
            del formatter


def board_generator_items(
    board: Any, pcbnew_module: Any
) -> tuple[int, tuple[Any, ...]]:
    """Return raw generator cardinality and freshly resolved safe native items.

    KiCad can expose PCB_GENERATOR pointers without their BOARD_ITEM inheritance
    in SWIG. ResolveItem restores the supported base wrapper once const native
    serialization supplies each UUID. Empty tuning patterns are deliberately
    omitted by KiCad's serializer; retain their raw count for source evidence.
    No native object, serialization, or inventory is cached between calls.
    """
    getter = getattr(board, "Generators", None)
    if not callable(getter):
        return 0, ()
    try:
        container = getter()
        try:
            items = tuple(container)
        except AttributeError:
            # BOARD_ITEM.Cast has no generator case, even for valid base wrappers.
            items = tuple(container[index] for index in range(len(container)))
        count = len(items)
        if not count:
            return 0, ()
        item_type = pcbnew_module.BOARD_ITEM
        generator_type = pcbnew_module.PCB_GENERATOR_T
        for item in items:
            if isinstance(item, item_type) and item.Type() != generator_type:
                raise GeneratorReadError("KiCad returned a non-generator board item.")
        if all(isinstance(item, item_type) for item in items):
            return count, items

        identifiers = _serialized_generator_ids(board, pcbnew_module)
        if len(identifiers) > count:
            raise GeneratorReadError("KiCad returned inconsistent generator counts.")
        resolved = []
        for identifier in identifiers:
            item = board.ResolveItem(pcbnew_module.KIID(identifier))
            if (
                not isinstance(item, item_type)
                or item.Type() != generator_type
                or str(item.m_Uuid.AsString()).lower() != identifier
            ):
                raise GeneratorReadError(
                    "KiCad could not resolve a native generator UUID."
                )
            resolved.append(item)
        return count, tuple(resolved)
    except GeneratorReadError:
        raise
    except Exception as error:
        raise GeneratorReadError(
            f"KiCad cannot read tuning generator context: {error}"
        ) from error

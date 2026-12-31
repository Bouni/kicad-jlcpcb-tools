"""Write what a board shows around its copper as text records, item by item.

A record changes when what it stands for changes, so impedance review hashes
the records to notice that a board it approved looks different now. They hold
KiCad's own serialized text, less zone fills, plot settings, a footprint's
description, BOM settings and hidden fields, and whatever lies only on layers
the caller leaves out. The rest stays in, so an edit that shows nowhere, such as
moving the grid origin, changes a record too.

Full-board formatting can update embedded-font caches, so only a detached
settings shadow is formatted that way; live items use const Format().
"""

from collections import OrderedDict
from collections.abc import Callable, Collection, Iterable
import hashlib
import json
import re
from threading import Lock
from typing import Any, Optional

from .. import BackendError
from ..guards import each, unguarded
from .board_items import (
    collection_items,
    container_items,
    generator_items,
    has_collection,
)
from .detached import empty_board, record_tokens
from .text_context import text_context_records

_FILL_CACHE_TOKEN = re.compile(r"\((filled_polygon|fill_segments|pcbplotparams)\b")
_FILL_STATE_TOKEN = re.compile(r"\(fill\s+yes(?=[\s()])")
_SEXPR_NAME = re.compile(r"\(\s*([\w_]+)")
_CONTEXT_GRAPHICS = {
    f"{prefix}_{kind}"
    for prefix in ("fp", "gr")
    for kind in ("line", "rect", "circle", "arc", "poly", "curve", "text", "text_box")
} | {"dimension", "target", "table", "barcode"}
_ContextRecordKey = tuple[str, frozenset[str], str]


class _ContextRecordCache:
    """Bound successful pure normalization; never retain native state or freshness.

    Keys contain exact freshly serialized text, the native collection and the
    layers left out. Text and immutable results count against the encoded payload
    limit; the layers don't, so a caller should pass one set for equal layers.
    Oversized or unfamiliar inputs stay cold.
    """

    def __init__(
        self,
        *,
        max_entries: int = 4096,
        max_bytes: int = 16 * 1024 * 1024,
        max_entry_bytes: int = 1024 * 1024,
    ) -> None:
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.max_entry_bytes = max_entry_bytes
        self.entries: OrderedDict[_ContextRecordKey, tuple[Optional[str], int]] = (
            OrderedDict()
        )
        self.payload_bytes = 0
        self.lock = Lock()

    def key(
        self,
        serialized: str,
        collection: str,
        unplotted_layers: frozenset[str],
    ) -> Optional[_ContextRecordKey]:
        """Admit only bounded plain immutable values with audited semantics."""
        if (
            type(serialized) is not str
            or len(serialized) > self.max_entry_bytes
            or collection
            not in {"", "GetFootprints", "GetDrawings", "Groups", "Generators"}
        ):
            return None
        return collection, unplotted_layers, serialized

    def get(self, key: _ContextRecordKey) -> tuple[bool, Optional[str]]:
        """Distinguish cached omitted drawings from a missing record."""
        with self.lock:
            entry = self.entries.get(key)
            if entry is None:
                return False, None
            self.entries.move_to_end(key)
            return True, entry[0]

    def put(self, key: _ContextRecordKey, result: Optional[str]) -> None:
        """Keep successful immutable results under strict entry/payload bounds."""
        strings = (key[0], key[2])
        if result is not None:
            if type(result) is not str or len(result) > self.max_entry_bytes:
                return
            strings += (result,)
        payload_bytes = sum(
            len(value.encode("utf-8", errors="surrogatepass")) for value in strings
        )
        if self.max_entries <= 0 or payload_bytes > min(
            self.max_entry_bytes, self.max_bytes
        ):
            return
        with self.lock:
            previous = self.entries.pop(key, None)
            if previous is not None:
                self.payload_bytes -= previous[1]
            while self.entries and (
                len(self.entries) >= self.max_entries
                or self.payload_bytes + payload_bytes > self.max_bytes
            ):
                _, (_, removed_bytes) = self.entries.popitem(last=False)
                self.payload_bytes -= removed_bytes
            self.entries[key] = result, payload_bytes
            self.payload_bytes += payload_bytes


_CONTEXT_RECORD_CACHE = _ContextRecordCache()


def _without_fill_cache(serialized: str) -> str:
    """Exclude generated fills and plot preferences, retaining PCB definitions."""
    if (
        _FILL_CACHE_TOKEN.search(serialized) is None
        and _FILL_STATE_TOKEN.search(serialized) is None
    ):
        # Most native item records contain no generated cache syntax. The same
        # token canonicalizer is sufficient; possible tokens even inside quotes
        # deliberately retain the conservative character/escape-aware filter.
        return _normalize_record_tokens(serialized)
    result = []
    position = 0
    quoted = False
    escaped = False
    while position < len(serialized):
        character = serialized[position]
        if character == "(" and not quoted:
            fill_state = _FILL_STATE_TOKEN.match(serialized, position)
            if fill_state is not None:
                # KiCad emits the bare yes from ZONE.IsFilled(), independently
                # of the nested fill-mode/thermal settings that define copper.
                result.append("(fill")
                position = fill_state.end()
                continue
            token = _FILL_CACHE_TOKEN.match(serialized, position)
            if token is not None:
                depth, end = 1, position + 1
                nested_quoted, nested_escaped = False, False
                while depth and end < len(serialized):
                    nested = serialized[end]
                    if nested == '"' and not nested_escaped:
                        nested_quoted = not nested_quoted
                    if not nested_quoted:
                        depth += (nested == "(") - (nested == ")")
                    nested_escaped = nested == "\\" and not nested_escaped
                    end += 1
                if depth:
                    raise BackendError("KiCad returned an incomplete zone record.")
                position = end
                continue
        if character == '"' and not escaped:
            quoted = not quoted
        escaped = character == "\\" and not escaped
        result.append(character)
        position += 1
    return _normalize_record_tokens("".join(result))


def _normalize_record_tokens(serialized: str) -> str:
    """Canonicalize native token whitespace without changing quoted contents."""
    # Whitespace outside quoted strings separates tokens only; removed cache
    # records must not leave a changing number of blank lines in the digest.
    tokens = re.findall(r'"(?:\\.|[^"\\])*"|[()]|[^\s()"]+', serialized)
    normalized = []
    previous = ""
    for token in tokens:
        if previous and previous != "(" and token != ")":
            normalized.append(" ")
        normalized.append(token)
        previous = token
    return "".join(normalized)


def settings_records(
    board: Any, pcbnew_module: Any, check: Callable[[], None] = unguarded
) -> list[str]:
    """Fingerprint a detached settings board; full formatting can update fonts."""
    io_class = getattr(pcbnew_module, "PCB_IO_KICAD_SEXPR", None)
    output_class = getattr(pcbnew_module, "STRING_FORMATTER", None)
    check()
    if (
        io_class is None
        or output_class is None
        or not hasattr(board, "GetDesignSettings")
        or not hasattr(io_class, "FormatBoardToFormatter")
    ):
        if hasattr(board, "GetDesignSettings"):
            settings = board.GetDesignSettings()
            check()
            if hasattr(settings, "GetBoardThickness"):
                return [f"board-thickness:{int(settings.GetBoardThickness())}"]
        return []
    check()
    try:
        with empty_board(pcbnew_module) as settings_board:
            # What a getter returns can be the board's own object, so the board
            # has to be there for the setter too.
            check()
            design_settings = board.GetDesignSettings()
            check()
            settings_board.SetDesignSettings(design_settings)
            check()
            enabled_layers = board.GetEnabledLayers()
            check()
            settings_board.SetEnabledLayers(enabled_layers)
            check()
            layer_ids = tuple(enabled_layers.Seq())
            # Read every setting _copy_settings in impedance/board_copy.py copies
            # for a capture. Title and property substitutions can change visible
            # text without changing a drawing's raw record.
            for suffix in ("PageSettings", "TitleBlock", "Properties"):
                check()
                getter = getattr(board, "Get" + suffix, None)
                if callable(getter):
                    value = getter()
                    check()
                    getattr(settings_board, "Set" + suffix)(value)
            for suffix in ("LayerName", "LayerType"):
                check()
                getter = getattr(board, "Get" + suffix, None)
                if callable(getter):
                    setter = getattr(settings_board, "Set" + suffix)
                    for layer_id in each(layer_ids, check):
                        setter(layer_id, getter(layer_id))
            output = output_class()
            formatter = io_class()
            formatter.FormatBoardToFormatter(output, settings_board)
            serialized = str(output.GetString())
    except BackendError:
        raise
    except Exception as error:
        raise BackendError(
            f"Cannot fingerprint rendered board settings: {error}"
        ) from error
    depth, start = 0, 0
    quoted, escaped = False, False
    records = []
    for index, character in enumerate(serialized):
        if character == '"' and not escaped:
            quoted = not quoted
        if not quoted:
            if character == "(":
                if depth == 1:
                    start = index
                depth += 1
            elif character == ")":
                depth -= 1
                if depth == 1:
                    token = _SEXPR_NAME.match(serialized, start)
                    if token is not None and token.group(1) in {
                        "general",
                        "layers",
                        "paper",
                        "title_block",
                        "property",
                        "setup",
                    }:
                        records.append(
                            _without_fill_cache(serialized[start : index + 1])
                        )
        escaped = character == "\\" and not escaped
    if depth != 0 or quoted:
        raise BackendError("KiCad returned an incomplete board settings record.")
    return records


def _direct_children(tokens: list[str]) -> Iterable[tuple[int, int]]:
    """Locate direct child records in an already validated native token stream."""
    depth, start = 0, 0
    for position, token in enumerate(tokens):
        if token == "(":
            if depth == 1:
                start = position
            depth += 1
        elif token == ")":
            depth -= 1
            if depth == 1:
                yield start, position + 1


def _record_is_context(tokens: list[str], unplotted_layers: Collection[str]) -> bool:
    """Exclude only audited graphics that lie on unplotted layers alone."""
    layers = []
    for start, end in _direct_children(tokens):
        if tokens[start + 1] in {"layer", "layers"}:
            for token in tokens[start + 2 : end - 1]:
                if token.startswith('"') and token.endswith('"'):
                    layers.append(token[1:-1])
    return not layers or any(layer not in unplotted_layers for layer in layers)


def _drawing_context_record(
    serialized: str, unplotted_layers: Collection[str]
) -> Optional[str]:
    """Retain unknown board items while omitting audited nonplotted graphics."""
    root = _SEXPR_NAME.match(serialized.lstrip())
    if root is not None and root.group(1) in _CONTEXT_GRAPHICS:
        tokens = record_tokens(serialized, root.group(1))
        if not _record_is_context(tokens, unplotted_layers):
            return None
    return _without_fill_cache(serialized)


def _footprint_context_record(
    serialized: str, unplotted_layers: Collection[str] = ()
) -> str:
    """Select render-relevant children while preserving geometry and unknown data.

    Only direct, audited metadata/graphics children can be omitted. Native shown
    text records separately retain plotted consumers of hidden or unplotted
    fields, description and keywords. Quoted and nested extensions stay literal.
    """
    root = _SEXPR_NAME.match(serialized.lstrip())
    if root is None or root.group(1) != "footprint":
        # Retain unfamiliar records in full rather than excluding unknown data.
        return serialized
    tokens = record_tokens(serialized, "footprint")
    retained, position = [], 0
    for start, end in _direct_children(tokens):
        retained.extend(tokens[position:start])
        child = tokens[start:end]
        name = child[1]
        omit = name in {"descr", "tags"}
        if name == "attr" and "(" not in child[2:-1]:
            child = (
                child[:2]
                + [
                    token
                    for token in child[2:-1]
                    if token not in {"exclude_from_pos_files", "exclude_from_bom"}
                ]
                + child[-1:]
            )
            omit = len(child) == 3
        elif name == "property":
            hidden = any(
                child[a:b] == ["(", "hide", "yes", ")"]
                for a, b in _direct_children(child)
            )
            omit = hidden or not _record_is_context(child, unplotted_layers)
        elif name in _CONTEXT_GRAPHICS:
            omit = not _record_is_context(child, unplotted_layers)
        if not omit:
            retained.extend(child)
        position = end
    retained.extend(tokens[position:])
    return "footprint-context:" + json.dumps(
        retained, ensure_ascii=True, separators=(",", ":")
    )


def _normalized_context_record(
    serialized: str,
    collection: str,
    unplotted_layers: frozenset[str],
) -> Optional[str]:
    """Reuse pure parsing only after the caller freshly serializes a native item.

    Settings, shown text, project files, copper geometry and zone readiness are
    deliberately outside this memo. No result certifies that a board is fresh.
    """
    key = _CONTEXT_RECORD_CACHE.key(serialized, collection, unplotted_layers)
    if key is not None:
        found, result = _CONTEXT_RECORD_CACHE.get(key)
        if found:
            return result
    if collection == "GetFootprints":
        result = _footprint_context_record(serialized, unplotted_layers)
    elif collection == "GetDrawings":
        result = _drawing_context_record(serialized, unplotted_layers)
    else:
        result = _without_fill_cache(serialized)
    if key is not None:
        _CONTEXT_RECORD_CACHE.put(key, result)
    return result


def read_context_records(
    board: Any,
    pcbnew_module: Any,
    vias: Iterable[Any],
    unplotted_layers: frozenset[str],
    check: Callable[[], None] = unguarded,
) -> list[str]:
    """Read rendered context, including fills, without changing the live board.

    Text and graphics on none but ``unplotted_layers`` are left out.
    """
    items = [(item, "") for item in vias]
    for method in ("GetFootprints", "GetDrawings", "Zones", "Groups"):
        check()
        if has_collection(board, method):
            items.extend(
                (item, method) for item in collection_items(board, method, check)
            )
    check()
    generators = generator_items(board, pcbnew_module, check)
    items.extend((item, "Generators") for item in generators.items)
    records = []
    if generators.unreached:
        # A generator no track or drawing belongs to cannot be formatted, but
        # its count still changes when one is added or removed.
        records.append(f"render-context:unreached-generators:{generators.unreached}")
    records.extend(settings_records(board, pcbnew_module, check))
    records.extend(text_context_records(board, pcbnew_module, unplotted_layers, check))
    if not items:
        return records
    formatter_class = getattr(pcbnew_module, "PCB_IO_KICAD_SEXPR", None)
    if formatter_class is None:
        formatter_class = getattr(pcbnew_module, "PCB_IO", None)
    formatter = formatter_class() if formatter_class is not None else None
    if formatter is None or not all(
        hasattr(formatter, name) for name in ("Format", "GetStringOutput")
    ):
        raise BackendError(
            "This KiCad version cannot fingerprint PCB context for review."
        )
    for item, collection in each(items, check):
        formatter.Format(item)
        serialized = str(formatter.GetStringOutput(True))
        # Cached plots contain the actual filled polygons. Omitting them from
        # the source revision could reuse old pixels after a live zone refill.
        if collection == "Zones":
            records.append(serialized)
        else:
            record = _normalized_context_record(
                serialized, collection, unplotted_layers
            )
            if record is not None:
                records.append(record)
        zones = (
            (item,)
            if collection == "Zones"
            else (
                container_items(item.Zones(), check)
                if collection == "GetFootprints" and hasattr(item, "Zones")
                else ()
            )
        )
        for zone in each(zones, check):
            if collection == "Zones":
                zone_record = serialized
            else:
                formatter.Format(zone)
                zone_record = str(formatter.GetStringOutput(True))
            readiness = []
            for name in ("IsFilled", "NeedRefill"):
                getter = getattr(zone, name, None)
                if callable(getter):
                    readiness.append((name, bool(getter())))
            # Associate flags with this zone, not a sorted multiset that could
            # remain unchanged when two different zones swap readiness states.
            zone_digest = hashlib.sha256(zone_record.encode("utf-8")).hexdigest()
            records.append(json.dumps((zone_digest, readiness), ensure_ascii=True))
    return records

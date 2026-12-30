"""Snapshot already-filled live geometry without changing the editor's board.

Full-board formatting can update embedded-font caches, so only a detached
settings shadow is formatted that way; live items use const Format().
"""

from typing import Any

from .board_items import (
    BoardCopyError,
    NativeBoardOwner,
    apply_text_context,
    collection_items,
    empty_board,
    load_document,
    native_io,
    record_tokens,
    resolve_text_context,
)

_REFILL_MESSAGE = (
    "Fill copper zones in KiCad (B), or enable Fill zones and reopen "
    "controlled-impedance review. Image rendering does not refill your board."
)
_ITEM_COLLECTIONS = ("GetFootprints", "GetTracks", "GetDrawings", "Zones")


def _check_named_nets(tokens: list[str]) -> None:
    """Reject legacy per-item numeric net mapping rather than mixing mappings."""
    for index in range(len(tokens) - 2):
        if tokens[index] == "(" and tokens[index + 1] == "net":
            if not tokens[index + 2].startswith('"'):
                raise BoardCopyError(
                    "Safe impedance snapshots require KiCad's named-net format "
                    "(KiCad 10 or newer). Numeric net codes are not supported."
                )


def _check_fills(collections: dict[str, tuple[Any, ...]]) -> None:
    """Refuse unfilled/flagged zones; flags cannot certify actual fill freshness."""
    zones = list(collections["Zones"])
    for footprint in collections["GetFootprints"]:
        if hasattr(footprint, "Zones"):
            zones.extend(footprint.Zones())
    for zone in zones:
        try:
            if not zone.IsOnCopperLayer() or zone.GetIsRuleArea():
                continue
            if not zone.IsFilled() or zone.NeedRefill():
                raise BoardCopyError(_REFILL_MESSAGE)
        except AttributeError as error:
            raise BoardCopyError(
                "KiCad cannot read copper-zone fill status. " + _REFILL_MESSAGE
            ) from error


def _copy_settings(source: Any, shadow: Any) -> None:
    """Copy non-geometric board values only into a temporary settings shadow.

    settings_records in kicad_backend/swig/context_records.py must read each of
    them too, or a capture could change without its approval lapsing.
    """
    for suffix in (
        "DesignSettings",
        "EnabledLayers",
        "PageSettings",
        "TitleBlock",
        "Properties",
    ):
        getattr(shadow, "Set" + suffix)(getattr(source, "Get" + suffix)())
    for layer in source.GetEnabledLayers().Seq():
        shadow.SetLayerName(layer, source.GetLayerName(layer))
        shadow.SetLayerType(layer, source.GetLayerType(layer))


def copy_for_render(
    board: Any, pcbnew_module: Any, *, allow_unfilled_zones: bool = False
) -> NativeBoardOwner:
    """Copy current unsaved geometry and native fill caches for read-only plotting.

    This deliberately does not refill. Native fill requires project rules and
    independent netclass state that the SWIG API cannot safely clone in full.
    Plugin review prepares the live board before snapshotting; standalone callers
    must supply filled boards. Unfilled or explicitly flagged copper is an
    actionable error, but these flags do not detect every stale fill cache.
    Diagnostic callers may explicitly allow existing unfilled/stale caches to
    locate intended zone boundaries; that does not certify copper for approval.
    """
    try:
        collections = {
            method: collection_items(board, method) for method in _ITEM_COLLECTIONS
        }
        if not allow_unfilled_zones:
            _check_fills(collections)
        text_context = resolve_text_context(board, pcbnew_module)
        with empty_board(pcbnew_module) as shadow:
            _copy_settings(board, shadow)
            output = pcbnew_module.STRING_FORMATTER()
            native_io(pcbnew_module).FormatBoardToFormatter(output, shadow)
            header = str(output.GetString()).strip()
        _check_named_nets(record_tokens(header, "kicad_pcb"))

        # Use a fresh formatter: full-board formatting clears its output pointer.
        formatter = native_io(pcbnew_module)
        records = []
        for items in collections.values():
            for item in items:
                formatter.Format(item)
                record = str(formatter.GetStringOutput(True)).strip()
                _check_named_nets(record_tokens(record))
                records.append(record)
        document = header[:-1] + "\n" + "\n".join(records) + "\n)\n"
        owner = load_document(document, pcbnew_module)
        try:
            detached = owner.board
            for method, items in collections.items():
                if len(collection_items(detached, method)) != len(items):
                    raise BoardCopyError(
                        "KiCad dropped geometry while parsing the board snapshot."
                    )
            # Restore built-in filename expansion without attaching the source
            # PROJECT (which would share mutable settings and caches).
            detached.SetFileName(str(board.GetFileName()))
            apply_text_context(board, detached, pcbnew_module, text_context)
            return owner
        except BaseException:
            owner.close()
            raise
    except BoardCopyError:
        raise
    except Exception as error:
        raise BoardCopyError(
            f"Cannot safely snapshot the live board: {error}"
        ) from error

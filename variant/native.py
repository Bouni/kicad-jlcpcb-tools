"""Write design-variant edits through KiCad's SWIG variant API.

The variant matrix reads the board through the backend (``assembly``); its
edits still reach the board here until they move behind the backend. The
adapter never selects a global editor variant or reads assignments from a
database. Its mutation boundary validates captured targets against a fresh
read, preserves unrelated native state, verifies read-back, and compensates
partial failures. ``SetModified`` marks native items; editor undo/save
lifecycle remains the action plugin's job.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Optional

from ..kicad_backend import BOARD_UNRESTORED, BoardLock
from ..lcsc import is_lcsc_part, normalize_lcsc
from ..part_assignments import assignment_names as _assignment_names
from .assembly import (
    BoardVariantSnapshot,
    NativeVariantError,
    StaleVariantTarget,
    VariantEdit,
)

EDITABLE_FIELDS = frozenset(("value", "lcsc", "bom", "pos", "pop"))
# KiCad footprint attributes: EXCLUDE_FROM_BOM, EXCLUDE_FROM_POS_FILES, DNP.
# Bit 32 is FP_JUST_ADDED, not population state.
FLAG_MASKS = {"bom": 8, "pos": 4, "pop": 64}

# A fresh read of the board, as the variant matrix interprets it.
Read = Callable[[], BoardVariantSnapshot]


@dataclass(frozen=True)
class _Record:
    """Raw fields and exclusion bits, retaining all attributes for Default."""

    fields: tuple[tuple[str, str], ...]
    attributes: int


@dataclass(frozen=True)
class _Write:
    component_id: str
    variant_name: str
    before: Optional[_Record]
    after: Optional[_Record]


def _uuid(item: Any) -> str:
    value = getattr(item, "m_Uuid", None)
    if value is None or not callable(getattr(value, "AsString", None)):
        raise NativeVariantError("KiCad component UUID access is unavailable")
    result = str(value.AsString())
    if not result:
        raise NativeVariantError("KiCad returned an empty component UUID")
    return result


def _required(item: Any, name: str, *args: Any) -> Any:
    method = getattr(item, name, None)
    if not callable(method):
        raise NativeVariantError(f"Required KiCad API is unavailable: {name}")
    return method(*args)


def _fields(fp: Any) -> dict[str, str]:
    return {str(f.GetName()): str(f.GetText()) for f in _required(fp, "GetFields")}


def _record(fp: Any, name: str) -> Optional[_Record]:
    """Capture raw Default or named state; None means no named record exists."""
    if not name:
        return _Record(tuple(sorted(_fields(fp).items())), int(fp.GetAttributes()))
    variant = _required(fp, "GetVariant", name)
    if variant is None:
        return None
    fields = tuple(sorted((str(k), str(v)) for k, v in variant.GetFields().items()))
    return _Record(
        fields,
        FLAG_MASKS["pop"] * bool(variant.GetDNP())
        | FLAG_MASKS["bom"] * bool(variant.GetExcludedFromBOM())
        | FLAG_MASKS["pos"] * bool(variant.GetExcludedFromPosFiles()),
    )


class VariantNativeAdapter:
    """Write captured component/variant edits to one live board.

    Targets are checked against a fresh read of the board, which the caller
    passes as ``read``. ``lock`` is the board's lock, shared with the rest
    of the plugin: the adapter writes nothing once it is tripped, and trips
    it when a failed write cannot be put back. Without one, it keeps a lock
    of its own.
    """

    def __init__(
        self,
        board: Any,
        variant_factory: Optional[Callable[[str], Any]] = None,
        *,
        lock: Optional[BoardLock] = None,
    ) -> None:
        self.board = board
        self.variant_factory = variant_factory
        self.lock = lock if lock is not None else BoardLock()

    def _footprints(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for fp in _required(self.board, "GetFootprints"):
            component_id = _uuid(fp)
            if component_id in result:
                raise NativeVariantError(
                    f"Duplicate native component UUID: {component_id}"
                )
            result[component_id] = fp
        return result

    def _prepare(
        self, edit: VariantEdit, snapshot: BoardVariantSnapshot, fp: Any
    ) -> _Write:
        target = edit.target
        if (target.board_id, target.board_token) != (
            snapshot.board_id,
            snapshot.board_token,
        ):
            raise StaleVariantTarget("The edit belongs to a different board lifetime")
        state = snapshot.get(target.component_id, target.variant_name)
        if state.source_revision != target.source_revision:
            raise StaleVariantTarget(
                f"{state.reference}/{target.variant_name}: source changed; refresh"
            )
        changes = dict(edit.changes)
        resets = set(edit.use_base)
        if len(changes) != len(edit.changes) or len(resets) != len(edit.use_base):
            raise NativeVariantError("An edit contains duplicate field keys")
        if (set(changes) | resets) - EDITABLE_FIELDS or set(changes) & resets:
            raise NativeVariantError("Unknown or conflicting editable field keys")
        if resets and (not target.variant_name or resets - {"value", "lcsc"}):
            raise NativeVariantError(
                "Use base is supported only for named-variant Value/LCSC fields"
            )
        for key, value in changes.items():
            if key in FLAG_MASKS:
                if type(value) is not bool:
                    raise NativeVariantError(
                        f"{key} requires a boolean inclusion value"
                    )
            elif not isinstance(value, str):
                raise NativeVariantError(f"{key} requires text")
            elif "\x00" in value:
                raise NativeVariantError(f"{key} cannot contain a NUL character")
            elif key == "lcsc" and value and not is_lcsc_part(value):
                raise NativeVariantError("LCSC must be empty or a C followed by digits")
        base = _record(fp, "")
        assert base is not None  # Only named records may be absent.
        before = _record(fp, target.variant_name) if target.variant_name else base
        fields = dict(before.fields) if before else {}
        # A new named record snapshots just the three effective exclusion flags;
        # Default and existing named records retain their captured raw attributes.
        attributes = (
            before.attributes if before else base.attributes & sum(FLAG_MASKS.values())
        )
        value_name = str(fp.Value().GetName())
        aliases = _assignment_names(dict(base.fields), fields)
        for key in resets:
            for name in aliases if key == "lcsc" else (value_name,):
                fields.pop(name, None)
        for key, value in changes.items():
            if key in FLAG_MASKS:
                mask = FLAG_MASKS[key]
                attributes = attributes & ~mask if value else attributes | mask
            else:
                names = set(aliases) if key == "lcsc" else {value_name}
                if key == "lcsc" and not names:
                    names.add("LCSC")
                for name in names:
                    fields[name] = normalize_lcsc(value) if key == "lcsc" else value
        after = (
            _Record(tuple(sorted(fields.items())), attributes)
            if before is not None or changes
            else None
        )
        return _Write(
            target.component_id,
            target.variant_name,
            before,
            after,
        )

    def _make_variant(self, name: str, record: _Record) -> Any:
        factory = self.variant_factory
        if factory is None:
            import pcbnew  # pylint: disable=import-error,import-outside-toplevel

            factory = pcbnew.FOOTPRINT_VARIANT
        variant = factory(name)
        variant.SetDNP(bool(record.attributes & FLAG_MASKS["pop"]))
        variant.SetExcludedFromBOM(bool(record.attributes & FLAG_MASKS["bom"]))
        variant.SetExcludedFromPosFiles(bool(record.attributes & FLAG_MASKS["pos"]))
        for key, value in record.fields:
            variant.SetFieldValue(key, value)
        return variant

    def _write(self, fp: Any, write: _Write, restore: bool = False) -> None:
        record = write.before if restore else write.after
        if write.variant_name:
            if record is None:
                if _record(fp, write.variant_name) is not None:
                    _required(fp, "DeleteVariant", write.variant_name)
            else:
                _required(
                    fp, "SetVariant", self._make_variant(write.variant_name, record)
                )
            return
        assert record is not None  # Default always has fields and attributes.
        desired = dict(record.fields)
        current = _fields(fp)
        for key in current.keys() - desired.keys():
            _required(fp, "Remove", _required(fp, "GetField", key))
        for key, value in desired.items():
            if key not in current or current[key] != value:
                _required(fp, "SetField", key, value)
                if key not in current:
                    field = _required(fp, "GetField", key)
                    _required(field, "SetVisible", False)
        if int(fp.GetAttributes()) != record.attributes:
            _required(fp, "SetAttributes", record.attributes)

    def _matches(self, fp: Any, write: _Write, restore: bool = False) -> bool:
        return _record(fp, write.variant_name) == (
            write.before if restore else write.after
        )

    def _prepare_edits(
        self, edits: Sequence[VariantEdit], read: Read
    ) -> tuple[dict[str, Any], list[_Write]]:
        """Validate every captured target and retain only raw native changes."""
        self.lock.check()
        before = read()
        footprints = self._footprints()
        prepared: list[_Write] = []
        seen: set[tuple[str, str]] = set()
        for edit in edits:
            key = (edit.target.component_id, edit.target.variant_name)
            if key in seen:
                raise NativeVariantError(
                    "Combine changes for each component/variant into one edit"
                )
            seen.add(key)
            if edit.target.component_id not in footprints:
                raise StaleVariantTarget("The target component no longer exists")
            write = self._prepare(edit, before, footprints[edit.target.component_id])
            if write.before != write.after:
                prepared.append(write)
        return footprints, prepared

    def edits_needed(self, edits: Sequence[VariantEdit], read: Read) -> bool:
        """Check for real changes before entering KiCad's undo/dirty wrapper."""
        _, prepared = self._prepare_edits(edits, read)
        return bool(prepared)

    def apply_edits(
        self, edits: Sequence[VariantEdit], read: Read
    ) -> BoardVariantSnapshot:
        """Validate the whole batch, write native state first, then verify it."""
        # Reprepare inside the host transaction; a read-only preflight cannot
        # authorize writes against a source that changed before the transaction.
        footprints, prepared = self._prepare_edits(edits, read)
        applied: list[_Write] = []
        try:
            for write in prepared:
                applied.append(write)  # A native setter may mutate and then fail.
                fp = footprints[write.component_id]
                self._write(fp, write)
                if not self._matches(fp, write):
                    raise NativeVariantError(
                        "Native setter did not preserve the requested state"
                    )
            if prepared:
                for component_id in {w.component_id for w in prepared}:
                    _required(footprints[component_id], "SetModified")
            after = read()
            for edit in edits:
                state = after.get(edit.target.component_id, edit.target.variant_name)
                expected_fields = dict(edit.changes)
                if edit.use_base:
                    base = after.get(edit.target.component_id, "")
                    expected_fields.update(
                        (key, getattr(base, key)) for key in edit.use_base
                    )
                for key, expected in expected_fields.items():
                    if key == "lcsc":
                        expected = normalize_lcsc(expected)
                    if getattr(state, key) != expected:
                        raise NativeVariantError(
                            f"{state.reference}/{state.variant_name or 'base'}: "
                            f"effective {key} read-back did not preserve the requested value"
                        )
            return after
        except Exception as exc:
            errors: list[str] = []
            for write in reversed(applied):
                try:
                    fp = footprints[write.component_id]
                    self._write(fp, write, restore=True)
                    if not self._matches(fp, write, restore=True):
                        raise NativeVariantError("restored state failed read-back")
                except Exception as rollback_exc:
                    errors.append(
                        f"{write.component_id}/{write.variant_name}: {rollback_exc}"
                    )
            if errors:
                self.lock.trip(BOARD_UNRESTORED)
                raise NativeVariantError(
                    "Native edit failed and recovery is incomplete; generation disabled. "
                    + "; ".join(errors)
                ) from exc
            raise NativeVariantError(
                f"Native edit failed; original native state restored: {exc}"
            ) from exc

"""Write component edits to the board open in KiCad, as one recoverable batch.

Every target is read and checked before anything is written: a footprint
that changed since its edit was made, one that shares its UUID with
another, or an edit the shared rules refuse, stops the whole batch. Each write is read
back, and if any write fails, every footprint the batch touched is put back
as it was. How fields are written and put back differs between KiCad
majors, so the dialect does it.

An edit for a design variant writes the footprint's record for it, whole,
and is read back and put back as a record.

KiCad's footprint dialog can give a footprint two fields with one name. It
saves both and keeps one, the later, when the board is reopened. A field
an edit sets is written into every field of that name and none is
deleted, so the edit holds whichever one KiCad keeps; each is read back
and put back. The state read from the footprint records every one, so
the checks compare them all.
"""

from collections.abc import Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Optional

from .. import (
    EDIT_RECOVERY_FAILED,
    BackendError,
    EditRecoveryFailed,
    EditRejected,
    StaleTarget,
)
from ..edits import (
    check_batch,
    check_unshared,
    copies,
    edited_record,
    edited_state,
    footprint_flags,
    same_state,
    stale_target,
    variant_gone,
    write_refused,
)
from ..records import ComponentEdit, ComponentState, VariantRecord, variant_revision
from .dialects import Dialect
from .read import (
    _EXCLUDE_FROM_BOM,
    _EXCLUDE_FROM_POS,
    live_revision,
    read_state,
    targets,
)
from .variants import read_definitions, read_record, read_variant_state, write_record

# The attribute bit of each exclusion an edit can set, as the reader reads them.
_FLAG_BITS = {
    "exclude_from_pos": _EXCLUDE_FROM_POS,
    "exclude_from_bom": _EXCLUDE_FROM_BOM,
}


@dataclass(frozen=True)
class _Captured:
    """A footprint's values, kept to write over and to put back exactly.

    ``record`` is its record for the edit's design variant: None for an edit
    of the footprint itself, or where it has no record for the variant.
    """

    state: ComponentState  # every field, those of a repeated name included
    attributes: int
    record: Optional[VariantRecord] = None  # noqa: UP045


@dataclass(frozen=True)
class _Planned:
    """One checked edit: its footprint, what it held, and what it will hold.

    ``state`` is the footprint's own state afterwards, for an edit of the
    footprint itself; ``record`` is a variant edit's record afterwards, None
    where the variant keeps no record.
    """

    footprint: Any
    edit: ComponentEdit
    before: _Captured
    state: Optional[ComponentState] = None  # noqa: UP045
    record: Optional[VariantRecord] = None  # noqa: UP045


def _attributes(before: _Captured, edit: ComponentEdit, dialect: Dialect) -> int:
    """Return the attribute bits with the edit's flags set or cleared."""
    attributes = before.attributes
    for name, value in edit.flags:
        bit = dialect.dnp_bit if name == "dnp" else _FLAG_BITS[name]
        attributes = attributes | bit if value else attributes & ~bit
    return attributes


def _write(footprint: Any, dialect: Dialect, pcbnew: Any, planned: _Planned) -> None:
    """Perform one edit's operations."""
    edit = planned.edit
    if edit.variant:
        write_record(pcbnew, footprint, edit.variant, planned.record)
        return
    dialect.write_fields(footprint, edit)
    attributes = _attributes(planned.before, edit, dialect)
    if attributes != planned.before.attributes:
        footprint.SetAttributes(attributes)


def _matches(
    footprint: Any, dialect: Dialect, state: ComponentState, attributes: int
) -> bool:
    """Check the footprint holds this state and these raw attribute bits.

    Every field is compared, each field of a repeated name in turn.
    """
    if not same_state(read_state(footprint, dialect), state):
        return False
    return int(footprint.GetAttributes()) == attributes


def _written(footprint: Any, dialect: Dialect, planned: _Planned) -> bool:
    """Check the footprint holds what the edit wrote: its state, or its variant's record.

    Every attribute bit is read back, not only the ones the edit sets. A
    variant's record must also be what KiCad reports for the variant: its
    flags through the variant's own getters, and its fields through KiCad's
    lookup, which raises BackendError where the two disagree.
    """
    edit = planned.edit
    if edit.variant:
        record = read_record(footprint, edit.variant)
        shown = read_variant_state(
            footprint, edit.variant, read_state(footprint, dialect)
        )
        flags = (shown.dnp, shown.exclude_from_bom, shown.exclude_from_pos)
        return (
            record == planned.record
            and record is not None
            and flags
            == (
                record.dnp,
                record.exclude_from_bom,
                record.exclude_from_pos,
            )
        )
    return _matches(
        footprint,
        dialect,
        planned.state,
        _attributes(planned.before, edit, dialect),
    )


def _restore(footprint: Any, dialect: Dialect, pcbnew: Any, planned: _Planned) -> bool:
    """Attempt every independent restoration, then check the whole state."""
    before = planned.before
    variant = planned.edit.variant
    if variant:
        with suppress(Exception):
            write_record(pcbnew, footprint, variant, before.record)
        try:
            return read_record(footprint, variant) == before.record
        except Exception:
            return False
    with suppress(Exception):
        footprint.SetAttributes(before.attributes)
    with suppress(Exception):
        dialect.restore_fields(footprint, copies(before.state))
    try:
        return _matches(footprint, dialect, before.state, before.attributes)
    except Exception:
        return False


def _plan(
    footprint: Any,
    uuid_count: int,
    dialect: Dialect,
    edit: ComponentEdit,
    own_flags: Iterable[tuple[str, bool]] = (),
) -> tuple[_Planned, bool]:
    """Check one edit against its footprint; return the plan and whether it changes it.

    ``own_flags`` are the flags the batch's edit of the footprint itself sets.
    """
    default = read_state(footprint, dialect)
    attributes = int(footprint.GetAttributes())
    revision = live_revision(footprint, uuid_count, default)
    if edit.variant:
        state = read_variant_state(footprint, edit.variant, default)
        revision = variant_revision(revision, edit.variant, state)
    if revision != edit.based_on:
        raise stale_target(str(footprint.GetReference()))
    if not edit.variant:
        after = edited_state(default, edit, new_fields_shown=dialect.shows_fields)
        planned = _Planned(footprint, edit, _Captured(default, attributes), after)
        return planned, not same_state(after, default)
    record = read_record(footprint, edit.variant)
    written = edited_record(state, record, edit, own_flags)
    captured = _Captured(default, attributes, record)
    return _Planned(footprint, edit, captured, record=written), written != record


def _prepare(
    board: Any, dialect: Dialect, edits: Sequence[ComponentEdit]
) -> list[_Planned]:
    """Check the whole batch against the board; keep the edits that change it."""
    batch = check_batch(edits)
    own_flags = footprint_flags(batch)
    found = targets(board, (edit.key for edit in batch))
    variants: Optional[set[str]] = None  # noqa: UP045
    prepared = []
    try:
        for edit in batch:
            if edit.key not in found:
                raise StaleTarget(
                    "A footprint to edit is no longer on the board; nothing was written."
                )
            footprint, uuid_count = found[edit.key]
            check_unshared(footprint.GetReference(), uuid_count)
            dialect.check_writable(edit)
            if edit.variant:
                if variants is None:
                    variants = {item.name for item in read_definitions(board)[1:]}
                if edit.variant not in variants:
                    raise variant_gone(edit.variant)
            planned, changes = _plan(
                footprint, uuid_count, dialect, edit, own_flags.get(edit.key, ())
            )
            if changes:
                prepared.append(planned)
    except BackendError:
        raise
    except Exception as error:
        raise EditRejected(str(error)) from error
    return prepared


def edits_needed(board: Any, dialect: Dialect, edits: Sequence[ComponentEdit]) -> bool:
    """Check a batch against the board without writing; return whether it changes it."""
    return bool(_prepare(board, dialect, edits))


def apply_edits(
    board: Any, dialect: Dialect, pcbnew: Any, edits: Sequence[ComponentEdit]
) -> None:
    """Write a checked batch; on any failure put every touched footprint back.

    ``pcbnew`` makes the records a variant edit writes. The caller owns
    KiCad's undo step. A failed write that is undone raises EditRejected
    naming the footprint and KiCad's message; one that cannot be undone
    raises EditRecoveryFailed, and the board must be inspected and reopened.
    """
    prepared = _prepare(board, dialect, edits)
    applied: list[_Planned] = []
    writing: Optional[tuple[str, str]] = None  # noqa: UP045
    try:
        for planned in prepared:
            writing = (str(planned.footprint.GetReference()), planned.edit.variant)
            applied.append(planned)
            _write(planned.footprint, dialect, pcbnew, planned)
            if not _written(planned.footprint, dialect, planned):
                raise RuntimeError("KiCad did not keep what was written")
        writing = None
        # A footprint edited for itself and for its variants is marked once.
        touched = {id(planned.footprint): planned.footprint for planned in applied}
        for footprint in touched.values():
            footprint.SetModified()
    except Exception as error:
        restored = [
            _restore(planned.footprint, dialect, pcbnew, planned)
            for planned in reversed(applied)
        ]
        if not all(restored):
            raise EditRecoveryFailed(EDIT_RECOVERY_FAILED) from error
        if isinstance(error, BackendError):
            raise
        if writing is None:
            raise EditRejected(str(error)) from error
        raise write_refused(*writing, error) from error

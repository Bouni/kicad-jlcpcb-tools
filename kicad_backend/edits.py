"""What an edit batch may ask for, and what a footprint holds once it is written.

Backends differ in how they write a footprint. The rules a batch must meet
and the state each edit leads to are decided here, once, so every backend
accepts the same batches and checks its writes against the same result.
"""

from collections.abc import Iterable, Sequence
from typing import Optional

from . import EditRejected, StaleTarget
from .records import (
    ComponentEdit,
    ComponentState,
    FieldRecord,
    VariantRecord,
    component_state,
)

FLAGS = ("dnp", "exclude_from_bom", "exclude_from_pos")


def _names(pairs: Iterable[tuple[str, object]], kind: str) -> list[str]:
    """Return the names of name/value pairs, rejecting an empty or repeated one."""
    names = []
    for pair in pairs:
        if len(pair) != 2 or not isinstance(pair[0], str) or not pair[0]:
            raise EditRejected(f"Each {kind} needs a name and a value")
        if pair[0] in names:
            raise EditRejected(f'"{pair[0]}" appears twice in one edit')
        names.append(pair[0])
    return names


def _check_use_base(edit: ComponentEdit, set_names: list[str]) -> None:
    """Reject a ``use_base`` no backend may perform.

    Only a design variant has text of its own to drop, and an edit cannot
    both set a field and drop it.
    """
    if not edit.use_base:
        return
    if not edit.variant:
        raise EditRejected("Only a design variant has fields of its own to drop")
    if any(not isinstance(name, str) or not name for name in edit.use_base):
        raise EditRejected("Each field to drop needs a name")
    if len(set(edit.use_base)) != len(edit.use_base):
        raise EditRejected("A field to drop appears twice in one edit")
    if set(edit.use_base) & set(set_names):
        raise EditRejected("One edit cannot both set a field and drop it")


def check_batch(edits: Sequence[ComponentEdit]) -> tuple[ComponentEdit, ...]:
    """Reject a batch no backend may write, before the board is read.

    Each footprint takes at most one edit for itself and one for each
    design variant, so a batch cannot depend on the order its edits are
    written in.
    """
    batch = tuple(edits)
    targets = set()
    for edit in batch:
        if not isinstance(edit, ComponentEdit):
            raise EditRejected("A batch holds ComponentEdits only")
        if not isinstance(edit.variant, str):
            raise EditRejected("A design variant is named by text")
        if (edit.key, edit.variant) in targets:
            raise EditRejected(
                "Combine changes for each footprint and variant into one edit"
            )
        targets.add((edit.key, edit.variant))
        set_names = _names(edit.set_fields, "field")
        _check_use_base(edit, set_names)
        if edit.variant and edit.field_visibility:
            raise EditRejected("A design variant shows or hides no field of its own")
        if any(not isinstance(text, str) for _name, text in edit.set_fields):
            raise EditRejected("Field text must be text")
        _names(edit.field_visibility, "visibility")
        if any(type(shown) is not bool for _name, shown in edit.field_visibility):
            raise EditRejected("Field visibility must be True or False")
        for name in _names(edit.flags, "flag"):
            if name not in FLAGS:
                raise EditRejected(f"Unknown footprint flag: {name}")
        if any(type(value) is not bool for _name, value in edit.flags):
            raise EditRejected("Footprint flags must be True or False")
    return batch


def check_unshared(reference: str, uuid_count: int) -> None:
    """Refuse an edit to a footprint whose UUID another on the board shares.

    KiCad tells footprints apart by UUID. Two that share one are keyed by
    their places on the board, which deleting or reordering footprints
    changes, so nothing tells an edit's target from the other for certain.
    """
    if uuid_count > 1:
        raise EditRejected(
            f"Footprint {reference} shares its UUID with another footprint, "
            "so it can't be told apart from it for certain; nothing was written."
        )


def stale_target(reference: str) -> StaleTarget:
    """Refuse an edit whose footprint has changed since the state it quotes."""
    return StaleTarget(
        f"Footprint {reference} changed since it was read, "
        "or another took its key; nothing was written."
    )


def variant_gone(name: str) -> StaleTarget:
    """Refuse an edit for a design variant the board no longer has."""
    return StaleTarget(
        f'Design variant "{name}" is no longer on the board; nothing was written.'
    )


def write_refused(reference: str, variant: str, error: BaseException) -> EditRejected:
    """Name the footprint whose write failed, once the batch has been put back."""
    where = f'{reference} in design variant "{variant}"' if variant else reference
    reason = str(error) or type(error).__name__
    return EditRejected(
        f"Writing {where} failed: {reason}. The board was put back as it was."
    )


def copies(state: ComponentState) -> dict[str, list[tuple[str, bool]]]:
    """Return (text, visible) of every field of each name, in the footprint's order.

    A name the footprint repeats lists each field of that name in turn.
    """
    held: dict[str, list[tuple[str, bool]]] = {name: [] for name in state.fields}
    for record in (*state.replaced_fields, *state.fields.values()):
        held[record.name].append((record.text, record.visible))
    return held


def edited_state(
    state: ComponentState, edit: ComponentEdit, *, new_fields_shown: bool = True
) -> ComponentState:
    """Return the state a footprint holds once ``edit`` is written to it.

    A field that is set keeps its place and visibility; a new field goes
    last and is shown, as KiCad adds one, unless the edit hides it. A name
    the footprint repeats is set, shown or hidden in every field of that
    name.
    """
    held = copies(state)
    for name, text in edit.set_fields:
        held[name] = [
            (text, shown) for _old, shown in held.get(name, [("", new_fields_shown)])
        ]
    for name, shown in edit.field_visibility:
        if name not in held:
            raise EditRejected(f'There is no "{name}" field to show or hide')
        held[name] = [(text, shown) for text, _old in held[name]]
    # The first field of each name in order, then each later one where it
    # replaced an earlier one: the order the footprint holds them in, as far
    # as the state records it, which resolves and digests the same way.
    records = [FieldRecord(name, *fields[0]) for name, fields in held.items()]
    later = dict.fromkeys(held, 1)
    for replaced in state.replaced_fields:
        if replaced.name in held:
            records.append(
                FieldRecord(replaced.name, *held[replaced.name][later[replaced.name]])
            )
            later[replaced.name] += 1
    return component_state(records, **_flags(state, edit.flags))


def footprint_flags(
    batch: Iterable[ComponentEdit],
) -> dict[str, tuple[tuple[str, bool], ...]]:
    """Return the flags each footprint's own edit in ``batch`` sets, by key."""
    return {edit.key: edit.flags for edit in batch if not edit.variant}


def edited_record(
    state: ComponentState,
    record: Optional[VariantRecord],  # noqa: UP045
    edit: ComponentEdit,
    own_flags: Iterable[tuple[str, bool]] = (),
) -> Optional[VariantRecord]:  # noqa: UP045
    """Return the record a footprint holds for ``edit.variant`` once it is written.

    ``state`` is the footprint's state in the variant and ``record`` its
    record for it, None where it has none. An edit that sets a field or a
    flag gives the variant a record, even with the value it already shows:
    from then on the variant keeps it when the footprint's own changes. A
    record keeps the flags it holds, whatever KiCad's getters report, so an
    edit of its text never writes a getter's answer into it. A new record
    holds no text of its own yet, and the flags the variant shows, which
    without a record are the footprint's own, as the batch leaves them:
    ``own_flags`` are those the batch's edit of the footprint itself sets.
    So only what the edit asks for changes. Dropping text a variant does
    not hold gives it no record. The edit changes the board when the
    record it returns differs from ``record``.
    """
    if record is None and not edit.set_fields and not edit.flags:
        return None
    if record is None:
        fields: dict[str, str] = {}
        flags = _flags(state, own_flags, edit.flags)
    else:
        fields = dict(record.fields)
        flags = {
            "dnp": record.dnp,
            "exclude_from_bom": record.exclude_from_bom,
            "exclude_from_pos": record.exclude_from_pos,
            **dict(edit.flags),
        }
    for name in edit.use_base:
        fields.pop(name, None)
    fields.update(edit.set_fields)
    return VariantRecord(fields, **flags)


def _flags(
    state: ComponentState, *changes: Iterable[tuple[str, bool]]
) -> dict[str, bool]:
    """Return the flags ``state`` holds once each of ``changes`` is set, in turn."""
    flags = {
        "dnp": state.dnp,
        "exclude_from_bom": state.exclude_from_bom,
        "exclude_from_pos": state.exclude_from_pos,
    }
    for change in changes:
        flags.update(change)
    return flags


def same_state(left: ComponentState, right: ComponentState) -> bool:
    """Return whether two states hold the same fields and flags, names in any order.

    Every field of a repeated name is compared, in turn.
    """
    return (
        copies(left),
        (left.dnp, left.exclude_from_bom, left.exclude_from_pos),
    ) == (
        copies(right),
        (right.dnp, right.exclude_from_bom, right.exclude_from_pos),
    )

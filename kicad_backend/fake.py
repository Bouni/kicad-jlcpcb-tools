"""A board held in memory, read and edited through the same interface as KiCad's.

Tests build components with ``component`` and ``pad`` and change
``FakeBackend.components`` to stand for edits made in the PCB editor. A
board with design variants keeps a ``VariantRecord`` for each footprint a
variant changes, as KiCad does.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Optional, Union
from uuid import NAMESPACE_URL, uuid5

from . import (
    EDIT_RECOVERY_FAILED,
    BoardChanged,
    BoardLock,
    EditRecoveryFailed,
    EditRejected,
    StaleTarget,
)
from .edits import check_batch, check_unshared, copies, edited_state
from .records import (
    BoardInfo,
    BoardSnapshot,
    ComponentEdit,
    ComponentRecord,
    ComponentState,
    CourtyardShape,
    FieldRecord,
    PadRecord,
    VariantDefinition,
    component_state,
    keyed_components,
    variant_state,
)


def board_info(
    file_name: str = "/project/board.kicad_pcb", *, token: str = "fake-board"
) -> BoardInfo:
    """Describe a board saved as ``file_name``."""
    return BoardInfo(token, file_name)


def pad(
    kind: str = "smd",
    *,
    has_hole: Optional[bool] = None,  # noqa: UP045
    number: str = "",
    position_nm: tuple[int, int] = (0, 0),
    size_nm: tuple[int, int] = (1_000_000, 1_000_000),
    orientation_deg: float = 0.0,
    shape: str = "rect",
    pin_function: str = "",
    on_copper: bool = True,
) -> PadRecord:
    """Build a pad; plated and bare holes have holes unless ``has_hole`` says.

    It is a 1 mm square on copper at the board's origin unless told otherwise.
    """
    return PadRecord(
        kind,
        kind in {"pth", "npth"} if has_hole is None else has_hole,
        number,
        position_nm,
        size_nm,
        orientation_deg,
        shape,
        pin_function,
        on_copper,
    )


def component(
    reference: str,
    *,
    uuid: Optional[str] = None,  # noqa: UP045
    value: str = "",
    footprint: str = "Lib:Footprint",
    fields: Union[Mapping[str, str], Iterable[tuple[str, str]], None] = None,
    hidden: Iterable[str] = (),
    dnp: bool = False,
    exclude_from_bom: bool = False,
    exclude_from_pos: bool = False,
    schematic_path: str = "",
    side: str = "top",
    position_nm: tuple[int, int] = (0, 0),
    orientation_deg: float = 0.0,
    pads: Iterable[PadRecord] = (),
    courtyard: Iterable[CourtyardShape] = (),
) -> ComponentRecord:
    """Build a footprint with Default only, fields in KiCad's order.

    KiCad lists Reference, Value, then the hidden Datasheet and Description,
    then the footprint's own fields: here ``fields`` in order, visible unless
    named in ``hidden``. A name already listed, one of those four or one that
    comes again in (name, text) pairs, adds another field of that name after
    the others, as a KiCad footprint can hold. The UUID defaults to one
    derived from the reference, so two footprints sharing a reference need
    their own.
    """
    hidden_names = {"Datasheet", "Description", *hidden}
    texts = {"Reference": reference, "Value": value, "Datasheet": "", "Description": ""}
    given = set(texts)
    repeated = []
    pairs = fields.items() if isinstance(fields, Mapping) else fields or ()
    for name, text in pairs:
        if name in given:
            repeated.append((name, text))
        else:
            given.add(name)
            texts[name] = text
    state = component_state(
        (
            FieldRecord(name, text, name not in hidden_names)
            for name, text in (*texts.items(), *repeated)
        ),
        dnp=dnp,
        exclude_from_bom=exclude_from_bom,
        exclude_from_pos=exclude_from_pos,
    )
    return ComponentRecord(
        str(uuid5(NAMESPACE_URL, f"fake-footprint:{reference}"))
        if uuid is None
        else uuid,
        reference,
        footprint,
        schematic_path,
        side,
        position_nm,
        orientation_deg,
        tuple(pads),
        tuple(courtyard),
        {"": state},
    )


@dataclass(frozen=True)
class VariantRecord:
    """A footprint's record for one design variant, as KiCad keeps it.

    ``fields`` holds the text the variant gives fields of its own. Once a
    footprint has a record for a variant, the variant's flags are the
    record's own; without one, the variant shows the footprint's fields and
    flags.
    """

    fields: Mapping[str, str] = field(default_factory=dict)
    dnp: bool = False
    exclude_from_bom: bool = False
    exclude_from_pos: bool = False


def _reference(state: ComponentState, current: str) -> str:
    """Return the reference a footprint holds in this state.

    KiCad's GetReference() reads the first Reference field, so an edit that
    sets it renames the footprint.
    """
    held = copies(state).get("Reference")
    return held[0][0] if held else current


class FakeBackend:
    """Serve a board from memory with the checks a real backend makes.

    Set ``board`` to None to close it, as the PCB editor can.
    ``fail_writes`` names footprints, by key, whose write changes them and
    then fails, as a KiCad setter can; ``fail_restores`` names those that
    cannot be put back afterwards. ``applied`` records the label of each
    batch that changed the board, as KiCad would give it an undo step; a
    batch that changes nothing is checked and not recorded. ``lock`` is the
    board's lock, as for ``SwigBackend``.

    ``variants`` defines the board's design variants after Default, and
    ``records`` holds each footprint's record for a variant by (key,
    variant); ``components`` hold the footprints' own Default states.
    ``current_variant`` is the editor's current variant.
    """

    def __init__(
        self,
        components: Iterable[ComponentRecord] = (),
        *,
        info: Optional[BoardInfo] = None,  # noqa: UP045
        lock: Optional[BoardLock] = None,  # noqa: UP045
        variants: Iterable[VariantDefinition] = (),
        records: Optional[Mapping[tuple[str, str], VariantRecord]] = None,  # noqa: UP045
        current_variant: str = "",
    ) -> None:
        self.components = tuple(components)
        self.variants = tuple(variants)
        self.records = dict(records or {})
        self.current_variant = current_variant
        board = info or board_info()
        self.board: Optional[BoardInfo] = (  # noqa: UP045
            replace(board, has_variants=True) if self.variants else board
        )
        self.reads = 0
        self.fail_writes: set[str] = set()
        self.fail_restores: set[str] = set()
        self.applied: list[str] = []
        self.lock = lock if lock is not None else BoardLock()

    def info(self) -> BoardInfo:
        """Describe the board; raise BoardChanged once it is closed."""
        if self.board is None:
            raise BoardChanged("The PCB editor no longer has an open board")
        return self.board

    def _in_variants(self, component: ComponentRecord) -> ComponentRecord:
        """Give a footprint its state in each design variant, from its records."""
        if not self.variants:
            return component
        default = component.default
        states = {"": default}
        for definition in self.variants:
            record = self.records.get((component.key, definition.name))
            states[definition.name] = (
                default
                if record is None
                else variant_state(
                    default,
                    record.fields,
                    dnp=record.dnp,
                    exclude_from_bom=record.exclude_from_bom,
                    exclude_from_pos=record.exclude_from_pos,
                )
            )
        return replace(component, states=states)

    def snapshot(self) -> BoardSnapshot:
        """Read every footprint in every variant, as a real backend reads the live board.

        A closed board raises BoardChanged.
        """
        info = self.info()
        self.reads += 1
        return BoardSnapshot(
            info,
            (VariantDefinition("", "Default"), *self.variants),
            tuple(
                self._in_variants(component)
                for component in keyed_components(self.components)
            ),
            self.current_variant,
        )

    def _prepare(
        self, edits: Sequence[ComponentEdit]
    ) -> list[tuple[str, int, ComponentState]]:
        """Check a batch against the board.

        Return each target's key and place on the board, with its new state.
        """
        self.lock.check()
        batch = check_batch(edits)
        self.info()
        components = keyed_components(self.components)
        places = {component.key: place for place, component in enumerate(components)}
        prepared = []
        for edit in batch:
            place = places.get(edit.key)
            if place is None:
                raise StaleTarget(
                    "A footprint to edit is no longer on the board; nothing was written."
                )
            component = components[place]
            check_unshared(component.reference, component.uuid_count)
            if component.revision != edit.based_on:
                raise StaleTarget(
                    f"Footprint {component.reference} changed since it was read, "
                    "or another took its key; nothing was written."
                )
            prepared.append((edit.key, place, edited_state(component.default, edit)))
        return prepared

    def edits_needed(self, edits: Sequence[ComponentEdit]) -> bool:
        """Check a batch without writing; return whether it changes the board."""
        with self.lock.watch():
            return any(
                state.revision != self.components[place].default.revision
                for _key, place, state in self._prepare(edits)
            )

    def _put(self, place: int, component: ComponentRecord) -> None:
        """Replace the footprint at one place on the board."""
        components = list(self.components)
        components[place] = component
        self.components = tuple(components)

    def apply(self, label: str, edits: Sequence[ComponentEdit]) -> BoardSnapshot:
        """Write a batch footprint by footprint, undoing it all if one write fails."""
        with self.lock.watch():
            prepared = self._prepare(edits)
            if all(
                state.revision == self.components[place].default.revision
                for _key, place, state in prepared
            ):
                return self.snapshot()
            written = []
            try:
                for key, place, state in prepared:
                    component = self.components[place]
                    if state.revision == component.default.revision:
                        continue
                    written.append((key, place, component))
                    self._put(
                        place,
                        replace(
                            component,
                            reference=_reference(state, component.reference),
                            states={"": state},
                        ),
                    )
                    if key in self.fail_writes:
                        raise RuntimeError(f"Writing {component.reference} failed")
            except RuntimeError as error:
                for key, place, component in reversed(written):
                    if key not in self.fail_restores:
                        self._put(place, component)
                if any(key in self.fail_restores for key, _place, _c in written):
                    raise EditRecoveryFailed(EDIT_RECOVERY_FAILED) from error
                raise EditRejected(str(error)) from error
            self.applied.append(label)
            return self.snapshot()

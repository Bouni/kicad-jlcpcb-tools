"""A board held in memory, read and edited through the same interface as KiCad's.

Tests build components with ``component`` and ``pad`` and change
``FakeBackend.components`` to stand for edits made in the PCB editor. A
board with design variants keeps a ``VariantRecord`` for each footprint a
variant changes, as KiCad does.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
import math
from typing import Optional, Union
from uuid import NAMESPACE_URL, uuid5

from . import (
    BOARD_REPLACED,
    EDIT_RECOVERY_FAILED,
    BackendError,
    BoardChanged,
    BoardLock,
    EditRecoveryFailed,
    StaleTarget,
    Unsupported,
)
from .edits import (
    check_batch,
    check_unshared,
    copies,
    edited_record,
    edited_state,
    footprint_flags,
    stale_target,
    variant_gone,
    write_refused,
)
from .records import (
    BoardInfo,
    BoardSnapshot,
    Capabilities,
    ComponentEdit,
    ComponentRecord,
    ComponentState,
    CourtyardShape,
    FieldRecord,
    PadRecord,
    VariantDefinition,
    VariantRecord,
    component_state,
    keyed_components,
)


def board_info(
    file_name: str = "/project/board.kicad_pcb", *, token: str = "fake-board"
) -> BoardInfo:
    """Describe a board saved as ``file_name``."""
    return BoardInfo(token, file_name)


def _box_around(
    centre: tuple[int, int], size: tuple[int, int], degrees: float
) -> tuple[int, int, int, int]:
    """Return the upright box around a rectangle turned about its centre."""
    turn = math.radians(degrees)
    cosine, sine = abs(math.cos(turn)), abs(math.sin(turn))
    width = round(size[0] * cosine + size[1] * sine)
    height = round(size[0] * sine + size[1] * cosine)
    left, top = centre[0] - width // 2, centre[1] - height // 2
    return left, top, left + width, top + height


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
    bbox_nm: Optional[tuple[int, int, int, int]] = None,  # noqa: UP045
) -> PadRecord:
    """Build a pad; plated and bare holes have holes unless ``has_hole`` says.

    It is a 1 mm square on copper at the board's origin unless told otherwise.
    Its box is the one around a rectangle of its size, turned as it is, unless
    ``bbox_nm`` gives it.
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
        bbox_nm or _box_around(position_nm, size_nm, orientation_deg),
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
class _Planned:
    """One edit of a batch, checked against the board.

    ``state`` is the footprint's own state afterwards, for an edit of the
    footprint itself, and ``record`` a variant edit's record afterwards.
    ``changed`` says whether writing it changes the board.
    """

    key: str
    place: int
    variant: str
    state: Optional[ComponentState]  # noqa: UP045
    record: Optional[VariantRecord]  # noqa: UP045
    changed: bool


def _reference(state: ComponentState, current: str) -> str:
    """Return the reference a footprint holds in this state.

    KiCad's GetReference() reads the first Reference field, so an edit that
    sets it renames the footprint.
    """
    held = copies(state).get("Reference")
    return held[0][0] if held else current


class FakeBoardView:
    """A design variant's view: the board as it was, with that variant current."""

    def __init__(self, backend: "FakeBackend", variant: str) -> None:
        self.closed = False
        self._backend = backend
        self._shown = replace(backend.snapshot(), current_variant=variant)
        self._text_variables = dict(backend.text_variables)

    @property
    def board(self) -> BoardSnapshot:
        """Return the board as it was; raise RuntimeError once the view is closed."""
        if self.closed:
            raise RuntimeError("The board view is closed.")
        return self._shown

    def close(self) -> None:
        """Close the view; closing again does nothing."""
        self.closed = True

    def _check_source(self) -> None:
        """Raise BoardChanged unless the board the view was made from is still open."""
        if self._backend.info().board_token != self._shown.info.board_token:
            raise BoardChanged(BOARD_REPLACED)

    def board_changed(self) -> bool:
        """Return whether the board was edited since, whichever variant is current."""
        self._check_source()
        current = replace(
            self._backend.snapshot(), current_variant=self._shown.current_variant
        )
        return current != self._shown

    def text_variables_changed(self) -> bool:
        """Return whether the test changed the project's text variables since."""
        self._check_source()
        if self.closed:
            raise RuntimeError("The board view is closed.")
        return self._backend.text_variables != self._text_variables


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

    ``capabilities`` are KiCad 10's, and ``settings_folder`` is what
    ``settings_dir`` returns; a test sets either to stand for another KiCad.
    ``text_variables`` are the project's, and ``aux_origin_nm`` is the
    board's drill and place file origin.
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
        self.board: Optional[BoardInfo] = info or board_info()  # noqa: UP045
        self.reads = 0
        self.fail_writes: set[str] = set()
        self.fail_restores: set[str] = set()
        self.applied: list[str] = []
        self.lock = lock if lock is not None else BoardLock()
        self.capabilities = Capabilities("10.0", layer_plots=True)
        self.settings_folder = ""
        self.text_variables: dict[str, str] = {}
        self.aux_origin_nm = (0, 0)

    def settings_dir(self) -> str:
        """Return the settings folder the test gave, or ""."""
        return self.settings_folder

    def info(
        self,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> BoardInfo:
        """Describe the board; raise BoardChanged once it is closed."""
        if guard is not None:
            guard()
        if self.board is None:
            raise BoardChanged("The PCB editor no longer has an open board")
        info = replace(self.board, has_variants=True) if self.variants else self.board
        if guard is not None:
            guard()
        return info

    def _in_variants(self, component: ComponentRecord) -> ComponentRecord:
        """Give a footprint its state in each design variant, from its records."""
        if not self.variants:
            return component
        default = component.default
        states = {"": default}
        for definition in self.variants:
            record = self.records.get((component.key, definition.name))
            states[definition.name] = (
                default if record is None else record.state(default)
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
            self.aux_origin_nm,
            self.current_variant,
        )

    def board_view(
        self,
        variant: str,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> FakeBoardView:
        """Show the board as one of its design variants has it."""
        major = int(self.capabilities.kicad_version.partition(".")[0])
        if major < 10:
            raise Unsupported(f"KiCad {major} has no design variants")
        if guard is not None:
            guard()
        view = FakeBoardView(self, variant)
        if guard is not None:
            guard()
        if variant not in {definition.name for definition in view.board.variants}:
            raise BackendError(f"The board has no design variant {variant!r}")
        return view

    def _prepare(self, edits: Sequence[ComponentEdit]) -> list[_Planned]:
        """Check a batch against the board, and work out what each edit leads to."""
        self.lock.check()
        batch = check_batch(edits)
        own_flags = footprint_flags(batch)
        self.info()
        components = keyed_components(self.components)
        places = {component.key: place for place, component in enumerate(components)}
        names = {definition.name for definition in self.variants}
        prepared = []
        for edit in batch:
            place = places.get(edit.key)
            if place is None:
                raise StaleTarget(
                    "A footprint to edit is no longer on the board; nothing was written."
                )
            component = self._in_variants(components[place])
            check_unshared(component.reference, component.uuid_count)
            if edit.variant and edit.variant not in names:
                raise variant_gone(edit.variant)
            if component.variant_revision(edit.variant) != edit.based_on:
                raise stale_target(component.reference)
            if not edit.variant:
                state = edited_state(component.default, edit)
                changed = state.revision != component.default.revision
                prepared.append(_Planned(edit.key, place, "", state, None, changed))
                continue
            held = self.records.get((edit.key, edit.variant))
            record = edited_record(
                component.states[edit.variant],
                held,
                edit,
                own_flags.get(edit.key, ()),
            )
            prepared.append(
                _Planned(edit.key, place, edit.variant, None, record, record != held)
            )
        return prepared

    def edits_needed(self, edits: Sequence[ComponentEdit]) -> bool:
        """Check a batch without writing; return whether it changes the board."""
        with self.lock.watch():
            return any(planned.changed for planned in self._prepare(edits))

    def _put(self, place: int, component: ComponentRecord) -> None:
        """Replace the footprint at one place on the board."""
        components = list(self.components)
        components[place] = component
        self.components = tuple(components)

    def _write(self, planned: _Planned) -> Union[ComponentRecord, VariantRecord, None]:
        """Write one checked edit; return what it wrote over, to put back."""
        if planned.variant:
            place = (planned.key, planned.variant)
            before = self.records.get(place)
            assert planned.record is not None  # A variant edit leads to a record.
            self.records[place] = planned.record
            return before
        component = self.components[planned.place]
        self._put(
            planned.place,
            replace(
                component,
                reference=_reference(planned.state, component.reference),
                states={"": planned.state},
            ),
        )
        return component

    def _restore(
        self, planned: _Planned, before: Union[ComponentRecord, VariantRecord, None]
    ) -> None:
        """Put back what one write wrote over."""
        if not planned.variant:
            assert isinstance(before, ComponentRecord)
            self._put(planned.place, before)
        elif before is None:
            self.records.pop((planned.key, planned.variant), None)
        else:
            assert isinstance(before, VariantRecord)
            self.records[(planned.key, planned.variant)] = before

    def apply(
        self,
        label: str,
        edits: Sequence[ComponentEdit],
        check: Optional[Callable[[BoardSnapshot], None]] = None,  # noqa: UP045
    ) -> BoardSnapshot:
        """Write a batch edit by edit, undoing it all if one write fails.

        ``check`` sees the board after the batch is planned and before the
        first write, where KiCad's undo step would have opened; planning
        asked the lock, and nothing runs in between.
        """
        with self.lock.watch():
            prepared = [planned for planned in self._prepare(edits) if planned.changed]
            if not prepared:
                return self.snapshot()
            if check is not None:
                check(self.snapshot())
            written: list[
                tuple[_Planned, Union[ComponentRecord, VariantRecord, None]]
            ] = []
            reference = ""
            try:
                for planned in prepared:
                    reference = self.components[planned.place].reference
                    written.append((planned, self._write(planned)))
                    if planned.key in self.fail_writes:
                        raise RuntimeError("KiCad refused it")
            except RuntimeError as error:
                for planned, before in reversed(written):
                    if planned.key not in self.fail_restores:
                        self._restore(planned, before)
                if any(planned.key in self.fail_restores for planned, _ in written):
                    raise EditRecoveryFailed(EDIT_RECOVERY_FAILED) from error
                raise write_refused(reference, written[-1][0].variant, error) from error
            self.applied.append(label)
            return self.snapshot()

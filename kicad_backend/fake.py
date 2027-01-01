"""A board held in memory, read and edited through the same interface as KiCad's.

Tests build components with ``component`` and ``pad`` and change
``FakeBackend.components`` to stand for edits made in the PCB editor. A
board with design variants keeps a ``VariantRecord`` for each footprint a
variant changes, as KiCad does.
"""

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
import math
from pathlib import Path
import re
from typing import Optional, Union
from uuid import NAMESPACE_URL, uuid5
from xml.sax.saxutils import escape
from zlib import crc32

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
from .guards import guarded
from .records import (
    BoardInfo,
    BoardLayer,
    BoardLayers,
    BoardSnapshot,
    Capabilities,
    ComponentEdit,
    ComponentRecord,
    ComponentState,
    CopperFacts,
    CopperLand,
    CopperTrack,
    CourtyardShape,
    EmptyZone,
    FieldRecord,
    GerberJob,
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


def board_layers(
    copper_count: int = 2,
    names: Optional[Mapping[str, str]] = None,  # noqa: UP045
) -> BoardLayers:
    """Give a board this many copper layers and the usual others.

    ``names`` holds the user's own name for a layer by KiCad's, and adds the
    layer if it is not one of them. KiCad keeps B.Cu enabled on a board of
    one copper layer.
    """
    names = names or {}
    inner = (f"In{layer}.Cu" for layer in range(1, copper_count - 1))
    sides = (
        f"{side}.{layer}"
        for layer in ("Mask", "Silkscreen", "Paste")
        for side in ("F", "B")
    )
    enabled = dict.fromkeys(("F.Cu", *inner, "B.Cu", *sides, "Edge.Cuts", *names))
    return BoardLayers(
        copper_count,
        tuple(BoardLayer(name, names.get(name, name)) for name in enabled),
    )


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


# KiCad's own names for the layers a board can have
_KICAD_LAYER = re.compile(
    r"[FB]\.(Cu|Mask|Paste|Silkscreen|Adhesive|Courtyard|Fab)"
    r"|In([1-9]|[12]\d|30)\.Cu|Edge\.Cuts|Margin"
    r"|User\.(Drawings|Comments|Eco[12]|[1-9]|[1-3]\d|4[0-5])"
)

# and the names its board files give them, where those differ
_BOARD_FILE_LAYER = re.compile(
    r"[FB]\.(Cu|Mask|Paste|SilkS|Adhes|CrtYd|Fab)"
    r"|In([1-9]|[12]\d|30)\.Cu|Edge\.Cuts|Margin"
    r"|(Dwgs|Cmts|Eco[12])\.User|User\.([1-9]|[1-3]\d|4[0-5])"
)


def _write(shown: BoardSnapshot, directory: str, name: str, text: str) -> None:
    """Write a line of text to a file named for the board, and say which variant."""
    path = Path(directory, f"{Path(shown.info.file_name).stem}-{name}")
    try:
        path.write_text(
            f"{text} of {shown.current_variant or 'Default'}\n", encoding="utf-8"
        )
    except OSError as error:
        raise BackendError(f"Could not write {path.name}") from error


def _write_gerbers(shown: BoardSnapshot, directory: str, job: GerberJob) -> None:
    """Write a file for each layer, naming the layer."""
    for plotted in job.layers:
        if not _KICAD_LAYER.fullmatch(plotted.layer):
            raise BackendError(f"KiCad has no layer named {plotted.layer}")
    for plotted in job.layers:
        _write(shown, directory, f"{plotted.suffix}.gbr", plotted.layer)


def _write_drill(shown: BoardSnapshot, directory: str) -> None:
    """Write KiCad's drill files and maps."""
    for name in ("PTH.drl", "NPTH.drl", "PTH-drl_map.pdf", "NPTH-drl_map.pdf"):
        _write(shown, directory, name, "Holes")


def _extent(
    shown: BoardSnapshot, copper: CopperFacts
) -> Optional[tuple[int, int, int, int]]:  # noqa: UP045
    """Return a box around a board's edges, parts and copper.

    It reaches 1 mm past the points they are at, since nothing is without a size.
    """
    points = [component.position_nm for component in shown.components]
    points += [land.center_nm for land in copper.lands]
    for track in copper.tracks:
        points += (track.start_nm, track.end_nm, track.arc_mid_nm or track.end_nm)
    if copper.bounds_nm:
        points += (copper.bounds_nm[:2], copper.bounds_nm[2:])
    if not points:
        return None
    xs, ys = zip(*points)
    size = 1_000_000
    return (min(xs) - size, min(ys) - size, max(xs) + size, max(ys) + size)


class FakeLayerPlotter:
    """Plot a board's layers as SVGs that hold a line of text.

    The text names the layer, the theme, the variant and the footprints, and has
    a number that changes with anything else about them or the copper.
    ``check`` is called before each plot, as for the SWIG backend's.
    """

    def __init__(
        self,
        backend: "FakeBackend",
        shown: BoardSnapshot,
        copper: CopperFacts,
        theme: str,
        check: Callable[[], None],
    ) -> None:
        self.copper_layers = copper.copper_layers
        self.edges_nm = copper.bounds_nm
        self.extent_nm = _extent(shown, copper)
        self._backend = backend
        self._shown = shown
        self._theme = theme
        self._state = crc32(repr((shown.components, copper)).encode())
        self._check = check
        self._closed = False

    def plot(self, layer: str) -> str:
        """Return a layer's SVG; raise RuntimeError once the plotter is closed."""
        if self._closed:
            raise RuntimeError("The layer plotter is closed.")
        if not _BOARD_FILE_LAYER.fullmatch(layer):
            raise BackendError(f"KiCad has no layer named {layer}")
        if self._backend.info().board_token != self._shown.info.board_token:
            raise BoardChanged(BOARD_REPLACED)
        self._check()
        variant = self._shown.current_variant or "Default"
        names = " ".join(c.reference for c in self._shown.components)
        text = escape(f"{layer} of {variant} in {self._theme}: {names} {self._state}")
        return (
            '<svg xmlns="http://www.w3.org/2000/svg" width="1mm" height="1mm" '
            f'viewBox="0 0 1 1"><desc>{text}</desc></svg>'
        )

    def close(self) -> None:
        """Close the plotter; closing again does nothing."""
        self._closed = True


def _filled(zones: Sequence[EmptyZone]) -> bool:
    """Say whether every zone is filled, with none marked to be again."""
    return all(zone.is_filled and not zone.needs_refill for zone in zones)


def _shown_facts(
    copper: CopperFacts,
    zones: Sequence[EmptyZone],
    context_layers: Mapping[str, frozenset[str]],
    unplotted_layers: frozenset[str],
    wants_outline: Callable[[CopperTrack, Sequence[CopperLand]], bool],
) -> CopperFacts:
    """Leave out the context and the outlines the caller does not want.

    How far each zone is filled is part of the context.
    """

    def shown(track: CopperTrack) -> CopperTrack:
        """Ask about an arc before its outline is there to see, as KiCad's reader does."""
        bare = replace(track, outline=())
        wanted = track.arc_mid_nm and wants_outline(bare, copper.lands)
        return track if wanted else bare

    return replace(
        copper,
        tracks=tuple(shown(track) for track in copper.tracks),
        context_records=tuple(
            record
            for record in copper.context_records
            if not (layers := context_layers.get(record))
            or not layers <= unplotted_layers
        )
        + tuple(repr((zone.uuid, _filled([zone]))) for zone in zones),
    )


class FakeBoardView:
    """A design variant's view: the board as it was, with that variant current."""

    def __init__(self, backend: "FakeBackend", variant: str) -> None:
        self.closed = False
        self.variant = variant
        self._backend = backend
        self._shown = replace(backend.snapshot(), current_variant=variant)
        self._layers = backend.layers()
        self._zones = backend.zones
        self._copper = backend.copper
        self._context_layers = dict(backend.context_layers)
        self._text_variables = dict(backend.text_variables)

    def close(self) -> None:
        """Close the view; closing again does nothing."""
        self.closed = True

    def layers(
        self,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> BoardLayers:
        """Return the layers the board had."""
        with guarded(guard):
            self._check_open()
            return self._layers

    def copper_facts(
        self,
        unplotted_layers: frozenset[str],
        wants_outline: Callable[[CopperTrack, Sequence[CopperLand]], bool],
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> CopperFacts:
        """Return the copper the board had, with the net classes it has now."""
        with guarded(guard):
            self._check_source()
            self._check_open()
            copper = replace(self._copper, net_classes=self._backend.copper.net_classes)
            return _shown_facts(
                copper,
                self._zones,
                self._context_layers,
                unplotted_layers,
                wants_outline,
            )

    def zones_filled(
        self,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> bool:
        """Say whether every zone was filled, with none marked to be again."""
        with guarded(guard):
            self._check_source()
            self._check_open()
            return _filled(self._zones)

    def layer_plotter(
        self,
        theme: str,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> FakeLayerPlotter:
        """Plot the variant's layers, until the view is closed."""
        with guarded(guard):
            self._check_source()
            self._check_open()
            return FakeLayerPlotter(
                self._backend, self._shown, self._copper, theme, self._check_open
            )

    def export_gerbers(self, directory: str, job: GerberJob) -> None:
        """Write a file for each layer, as plotted from the variant."""
        self._check_source()
        self._check_open()
        self._backend.gerber_jobs.append(job)
        _write_gerbers(self._shown, directory, job)

    def export_drill(self, directory: str) -> None:
        """Write the variant's drill files and maps."""
        self._check_source()
        self._check_open()
        _write_drill(self._shown, directory)

    def _check_open(self) -> None:
        """Raise RuntimeError once the view is closed."""
        if self.closed:
            raise RuntimeError("The board view is closed.")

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
        # KiCad keeps net classes in the project, so editing one leaves the board.
        copper = replace(self._backend.copper, net_classes=self._copper.net_classes)
        return (current, self._backend.layers(), self._backend.zones, copper) != (
            self._shown,
            self._layers,
            self._zones,
            self._copper,
        )

    def text_variables_changed(self) -> bool:
        """Return whether the test changed the project's text variables since."""
        self._check_source()
        self._check_open()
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
    board's drill and place file origin. ``board_layers`` are its layers.

    ``zones`` holds the copper zones, one with copper as an EmptyZone without
    empty layers. A refill gives each of them copper but those ``unfillable``
    names by UUID. ``gerber_jobs`` keeps each job plotted from the board or a
    view of it. The files hold a line of text.

    ``copper`` holds the board's copper, each arc with its outline, and every
    context record. ``context_layers`` names the layers a record's thing lies
    on; one it does not name is never left out.

    ``selected`` holds the keys of the footprints selected in the editor,
    ``project`` the name of its project, ``saves`` how often the board was
    saved, and ``drc_report`` what the design rule check writes.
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
        self.board_layers = board_layers()
        self.order_number_placeholders = 0
        self.selected: tuple[str, ...] = ()
        self.project: Optional[str] = None  # noqa: UP045
        self.saves = 0
        self.drc_report = "** Found 0 DRC violations **\n"
        self.zones: tuple[EmptyZone, ...] = ()
        self.unfillable: set[str] = set()
        self.gerber_jobs: list[GerberJob] = []
        self.copper = CopperFacts(("F.Cu", "B.Cu"))
        self.context_layers: dict[str, frozenset[str]] = {}

    def _major(self) -> int:
        """Return the major version of the KiCad this stands for."""
        return int(self.capabilities.kicad_version.partition(".")[0])

    def build_version(self) -> str:
        """Return a release of the KiCad this stands for."""
        return f"{self.capabilities.kicad_version}.1"

    def settings_dir(self) -> str:
        """Return the settings folder the test gave, or ""."""
        return self.settings_folder

    def info(
        self,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> BoardInfo:
        """Describe the board; raise BoardChanged once it is closed."""
        with guarded(guard):
            if self.board is None:
                raise BoardChanged("The PCB editor no longer has an open board")
            if self.variants:
                return replace(self.board, has_variants=True)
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
        major = self._major()
        if major < 10:
            raise Unsupported(f"KiCad {major} has no design variants")
        with guarded(guard):
            view = FakeBoardView(self, variant)
            if variant and variant not in {known.name for known in self.variants}:
                raise BackendError(f"The board has no design variant {variant!r}")
            return view

    def layers(
        self,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> BoardLayers:
        """Return the layers the test gave the board."""
        with guarded(guard):
            self.info()
            return self.board_layers

    def copper_facts(
        self,
        unplotted_layers: frozenset[str],
        wants_outline: Callable[[CopperTrack, Sequence[CopperLand]], bool],
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> CopperFacts:
        """Return the copper the test gave the board."""
        major = self._major()
        if major < 9:
            raise Unsupported(
                f"KiCad {major} does not say what copper a pad or via has on each layer"
            )
        with guarded(guard):
            self.info()
            return _shown_facts(
                self.copper,
                self.zones,
                self.context_layers,
                unplotted_layers,
                wants_outline,
            )

    def zones_filled(
        self,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> bool:
        """Say whether every zone is filled, with none marked to be again."""
        with guarded(guard):
            self.info()
            return _filled(self.zones)

    def layer_plotter(
        self,
        theme: str,
        guard: Optional[Callable[[], None]] = None,  # noqa: UP045
    ) -> FakeLayerPlotter:
        """Plot the board's layers as they are now."""
        if not self.capabilities.layer_plots:
            raise Unsupported(
                "Images of the board need KiCad 10 or newer. "
                f"This is KiCad {self.capabilities.kicad_version}."
            )
        with guarded(guard):
            return FakeLayerPlotter(
                self, self.snapshot(), self.copper, theme, lambda: None
            )

    def export_gerbers(self, directory: str, job: GerberJob) -> None:
        """Write a file for each layer, as plotted from the open board."""
        shown = self.snapshot()
        self.gerber_jobs.append(job)
        _write_gerbers(shown, directory, job)

    def export_drill(self, directory: str) -> None:
        """Write the open board's drill files and maps."""
        _write_drill(self.snapshot(), directory)

    def refill_zones(self) -> None:
        """Fill every zone, though the unfillable ones get no copper."""
        with self.lock.watch():
            self.lock.check()
            self.lock.admit(self.info().board_token)
        self.zones = tuple(
            replace(
                zone,
                empty_layers=zone.empty_layers if zone.uuid in self.unfillable else (),
                is_filled=True,
                needs_refill=False,
            )
            for zone in self.zones
        )

    def empty_zones(self) -> tuple[EmptyZone, ...]:
        """Return the zones without copper on a layer."""
        self.info()
        return tuple(zone for zone in self.zones if zone.empty_layers)

    def project_name(self) -> Optional[str]:  # noqa: UP045
        """Return the project the test named, while a board is open."""
        return None if self.board is None else self.project

    def save(self) -> None:
        """Count a save; no file is written."""
        self.info()
        self.saves += 1

    def run_drc(self, report_path: str) -> None:
        """Write the report the test gave."""
        self.info()
        Path(report_path).write_text(self.drc_report, encoding="utf-8")

    def count_order_number_placeholders(self) -> int:
        """Return the number of silkscreen placeholders the test supplied."""
        self.info()
        return self.order_number_placeholders

    def select(self, keys: Collection[str]) -> None:
        """Select the footprints on the board among these."""
        self.info()
        components = keyed_components(self.components)
        self.selected = tuple(c.key for c in components if c.key in keys)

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

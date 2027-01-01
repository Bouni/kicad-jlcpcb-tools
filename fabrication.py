"""Handles the generation of the Gerber files, the BOM and the POS file."""

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
import csv
from dataclasses import dataclass
from functools import partial
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, Optional
import unicodedata

from .board_parts import (
    ASSEMBLY_FACTS,
    is_in_bom,
    is_placed,
    library_item_name,
    part_facts,
    require_single_references,
)
from .bom_csv import BomGroup, plan_bom
from .copper_zones import EmptyCopperZone, empty_copper_zones
from .correction_data import (
    AnyCorrection,
    Correction,
    LcscCorrection,
    match_correction,
    resolve_shared_corrections,
)
from .fabrication_archive import (
    ArchiveEntry,
    artifact_publication,
    build_archive,
    collect_gerber_entries,
)
from .jlcfootprint.report import CplPlacement, Rule
from .kicad_backend import GerberJob, GerberLayer
from .lcsc import is_lcsc_part, normalize_lcsc
from .placements import (
    component_placement,
    cpl_row,
    footprint_facts,
    jlc_cpl_row,
    placement_facts,
)
from .repeated_references import is_left_out, place_text, require_matching_copies

if TYPE_CHECKING:
    from .jlcfootprint.controller import CheckedPart
    from .kicad_backend import (
        BoardBackend,
        BoardLayers,
        BoardOutput,
        BoardSnapshot,
        BoardView,
        ComponentRecord,
    )

    # Judges the board's parts against JLC's footprints, by component key.
    PartCheck = Callable[[BoardSnapshot], Mapping[str, CheckedPart]]


@dataclass
class FabricationInputs:
    """Supply the same settings, board reads and parts store as the editor."""

    settings: dict[str, Any]
    _read_board: Callable[[], "BoardSnapshot"]
    _held_board: Callable[[], "BoardSnapshot"]
    store: Any = None


@dataclass(frozen=True)
class OutputAssemblySnapshot:
    """Keep BOM and CPL on one native assembly state throughout generation."""

    bom_groups: tuple[BomGroup, ...]
    cpl_rows: tuple[tuple[Any, ...], ...]
    # Each placed part's reference and how JLC's footprint of it placed it, when
    # the CPL was made from those footprints.
    jlc_placements: tuple[tuple[str, CplPlacement], ...] = ()


@dataclass(frozen=True)
class _OrdinaryGeneration:
    """Retain ordinary assembly rows together with their native source check."""

    output: OutputAssemblySnapshot
    validate_source: Callable[[], None]


@dataclass
class _Generation:
    """Own the captured source, the view it is plotted from, and staging together."""

    directory: TemporaryDirectory
    output: OutputAssemblySnapshot
    validate_source: Callable[[], "BoardSnapshot"]
    geometry: tuple[Any, ...]
    original_gerberdir: str
    view: Optional["BoardView"] = None  # noqa: UP045


def _variant_filename_label(name: str) -> str:
    """Keep variant names readable while removing unsafe filename characters."""
    return re.sub(
        r'[<>:"/\\|?*\x00-\x1f]+', "-", unicodedata.normalize("NFC", name)
    ).strip(" .-")


def _gerber_layers(
    layers: "BoardLayers",
    layer_count: Optional[int],  # noqa: UP045
) -> tuple[GerberLayer, ...]:
    """List the layers JLCPCB needs for a board, in the order they are plotted.

    ``layer_count`` is the number of copper layers to order, the board's own
    unless the user chose one.
    """
    copper = layer_count or layers.copper_count
    top = [
        GerberLayer("F.Cu", "CuTop", "Top layer"),
        GerberLayer("F.Silkscreen", "SilkTop", "Silk top"),
        GerberLayer("F.Mask", "MaskTop", "Mask top"),
        GerberLayer("F.Paste", "PasteTop", "Paste top"),
    ]
    inner = [
        GerberLayer(f"In{layer}.Cu", f"CuIn{layer}", f"Inner layer {layer}")
        for layer in range(1, copper - 1)
    ]
    # Silkscreen needs no copper under it, so JLCPCB prints a bottom legend
    # even on a board with a single copper layer.
    # https://jlcpcb.com/blog/single-sided-pcb-design
    bottom_silk = GerberLayer("B.Silkscreen", "SilkBottom", "Silk bottom")
    bottom = [
        GerberLayer("B.Cu", "CuBottom", "Bottom layer"),
        bottom_silk,
        GerberLayer("B.Mask", "MaskBottom", "Mask bottom"),
        GerberLayer("B.Paste", "PasteBottom", "Paste bottom"),
    ]
    # On a single sided PCB, bottom copper, mask and paste describe a side that
    # is not manufactured. JLCPCB publishes no layer set for a 1-layer order,
    # so this follows from the board rather than from their spec.
    sides = [*top, bottom_silk] if copper == 1 else [*top, *inner, *bottom]
    # Every layer the user gave a name with "JLC_" in it is plotted too.
    named = [
        GerberLayer(layer.name, name, name)
        for layer in layers.enabled
        if "JLC_" in (name := layer.user_name.upper())
    ]
    return (*sides, GerberLayer("Edge.Cuts", "EdgeCuts", "Edges"), *named)


def _single_line(text: Any) -> str:
    """Fold catalog line breaks into spaces so each BOM row stays on one line."""
    return re.sub(r"[\r\n]+", " ", str(text or ""))


class Fabrication:
    """Contains all functionality to generate the JLCPCB production files."""

    _staging: Optional[Path] = None

    def __init__(
        self,
        parent: Any,
        backend: "BoardBackend",
        *,
        directory: Optional[Path] = None,
        destination: Optional[Path] = None,
        keep_plots: bool = False,
        lookup: Optional[Callable[[str], dict[str, Any]]] = None,
    ) -> None:
        self.parent = parent
        self._staging = directory
        self._keep_plots = keep_plots
        self._lookup = lookup
        self.logger = logging.getLogger(__name__)
        self.backend = backend
        self.variant_name = ""
        self._generation: Optional[_Generation] = None  # noqa: UP045
        self._ordinary_generation: Optional[_OrdinaryGeneration] = None  # noqa: UP045
        self.path, self.filename = os.path.split(backend.info().file_name)
        if directory is not None:
            self.outputdir = str(destination or directory)
            self.gerberdir = str(directory / "gerber")
            # Plotting clears this directory, so never adopt an existing one.
            Path(self.gerberdir).mkdir(parents=True)
        else:
            self.create_folders()

    def create_folders(self) -> None:
        """Create the editor's output folders."""
        self.outputdir = os.path.join(self.path, "jlcpcb", "production_files")
        Path(self.outputdir).mkdir(parents=True, exist_ok=True)
        self.gerberdir = os.path.join(
            self.path, "jlcpcb", "gerber", Path(self.filename).stem
        )
        Path(self.gerberdir).mkdir(parents=True, exist_ok=True)

    @property
    def output_snapshot(self) -> Optional[OutputAssemblySnapshot]:  # noqa: UP045
        """Expose only the frozen rows of the current generation."""
        operation = getattr(self, "_generation", None)
        if operation is None:
            operation = getattr(self, "_ordinary_generation", None)
        return operation.output if operation is not None else None

    @staticmethod
    def _ordinary_source(board: "BoardSnapshot") -> tuple[Any, ...]:
        """Return what the BOM and CPL are made from, to tell two reads apart.

        Each footprint's assembly facts stay with its own placement. A logo
        can share a part's reference, and if the two trade places the board
        still has the same parts and the same places.
        """
        footprints = []
        for component in board.components:
            part = part_facts(component)
            facts = tuple(part[key] for key in ASSEMBLY_FACTS)
            footprints.append((component_placement(component), facts))
        return board.info.file_name, board.aux_origin_nm, sorted(footprints)

    def _read_parts(self) -> tuple["BoardSnapshot", list[dict[str, Any]]]:
        """Read the board once and derive its parts list from the same snapshot."""
        board = self.parent._read_board()
        return board, self.parent.store.rows(board)

    def _log_artwork(self, parts: Iterable[dict[str, Any]]) -> None:
        """Log the drawings left out of files that their own flags include them in.

        One with part number text could be a part, so it gets a warning.
        """
        # Dicts keep the order and name matching copies once.
        drawings: dict[str, None] = {}
        numbered: dict[str, None] = {}
        for part in parts:
            if not part["is_artwork"] or is_left_out(part):
                continue
            named = f"{part['reference']} ({part['footprint']}"
            if text := part["unread_number"]:
                numbered[f'{named}, "{text}")'] = None
            else:
                drawings[f"{named})"] = None
        if drawings:
            self.logger.info(
                "Left out of the BOM and CPL, with no pads, LCSC number or MPN: %s",
                ", ".join(drawings),
            )
        if numbered:
            self.logger.warning(
                "Left out of the BOM and CPL, with no pads and a part number that is "
                "neither one LCSC number nor an MPN: %s. Give a footprint an LCSC "
                "number or an MPN to include it.",
                ", ".join(numbered),
            )

    def _warn_unnamed(self, parts: Iterable[dict[str, Any]]) -> None:
        """Warn of parts with no reference, which neither file can name."""
        unnamed = [
            f"{part['footprint']}, {place_text(part)}"
            for part in parts
            if not (
                part["reference"].strip() or part["is_artwork"] or is_left_out(part)
            )
        ]
        if unnamed:
            self.logger.warning(
                "Left out of the BOM and CPL, with no reference: %s",
                "; ".join(unnamed),
            )

    def begin_ordinary_generation(
        self,
        corrections: tuple[AnyCorrection, ...],
        check: Optional["PartCheck"] = None,  # noqa: UP045
    ) -> OutputAssemblySnapshot:
        """Freeze ordinary BOM, placements and checks from one native mapping read.

        With a ``check``, the CPL places each part by JLC's footprint of it, and
        the corrections place those the check gives no turn.
        """
        if self.output_snapshot is not None:
            raise RuntimeError("A fabrication generation is already in progress")
        self._require_output_snapshot()
        self._check_corrections(corrections)
        board, parts = self._read_parts()
        require_matching_copies(parts)
        self._log_artwork(parts)

        def made_from(read: "BoardSnapshot") -> tuple[Any, ...]:
            """Return what the files are made from; only the check looks at the pads."""
            return (
                self._ordinary_source(read),
                footprint_facts(read) if check else None,
            )

        source = made_from(board)

        def validate_source() -> None:
            """Reject changed assembly data or physical placement before output.

            The source leaves out what only the copy check compares, such as
            a footprint's library, so the fresh read is checked for copies too.
            """
            fresh, fresh_parts = self._read_parts()
            require_matching_copies(fresh_parts)
            if made_from(fresh) != source:
                raise RuntimeError(
                    "Board assembly data or placement changed during generation; generate again"
                )

        bom_groups = self._bom_groups(parts)
        if check is None:
            output = OutputAssemblySnapshot(
                bom_groups, self._cpl_rows(board, corrections)
            )
        else:
            output = OutputAssemblySnapshot(
                bom_groups, *self._jlc_cpl(board, corrections, check(board))
            )
        validate_source()
        self._ordinary_generation = _OrdinaryGeneration(output, validate_source)
        return output

    def end_ordinary_generation(self) -> None:
        """Release ordinary source rows after success, cancellation or failure."""
        self._ordinary_generation = None

    def _artifact_name(
        self,
        prefix: str,
        extension: str,
        variant_name: Optional[str] = None,  # noqa: UP045
    ) -> str:
        """Keep complete readable names and reject unusable filesystem components."""
        stem = Path(self.filename).stem
        variant_name = self.variant_name if variant_name is None else variant_name
        suffix = ""
        if variant_name:
            readable = _variant_filename_label(variant_name)
            if not readable:
                raise ValueError(
                    f"Variant {variant_name!r} has an empty filename label; rename it."
                )
            suffix = f"--variant-{readable}"
        name = f"{prefix}-{stem}{suffix}.{extension}"
        if len(name.encode("utf-8")) > 255:
            raise ValueError(
                f"Output filename exceeds 255 UTF-8 bytes: {name!r}. "
                "Shorten the board or variant name."
            )
        return name

    def get_gerber_zip_path(self) -> str:
        """Return the full path to the generated Gerber ZIP file."""
        return os.path.join(self.outputdir, self._artifact_name("GERBER", "zip"))

    def get_cpl_csv_path(self) -> str:
        """Return the full path to the generated CPL CSV file."""
        return os.path.join(self.outputdir, self._artifact_name("CPL", "csv"))

    def get_bom_csv_path(self) -> str:
        """Return the full path to the generated BOM CSV file."""
        return os.path.join(self.outputdir, self._artifact_name("BOM", "csv"))

    def get_artifact_paths(self) -> dict[str, str]:
        """Return all generated production artifact paths."""
        return {
            "gerber_zip": self.get_gerber_zip_path(),
            "cpl_csv": self.get_cpl_csv_path(),
            "bom_csv": self.get_bom_csv_path(),
        }

    def get_staged_artifact_paths(self) -> dict[str, str]:
        """Use private files for saved-board exports and editor variants."""
        paths = self.get_artifact_paths()
        if self._generation is not None:
            directory = Path(self._generation.directory.name)
        elif self._staging is not None:
            directory = self._staging
        else:
            return paths
        return {key: str(directory / Path(path).name) for key, path in paths.items()}

    def _require_output_snapshot(self) -> None:
        """Never reuse a named filename with the ordinary Default export path."""
        if getattr(self, "variant_name", "") and self.output_snapshot is None:
            raise RuntimeError(
                "Named-variant output requires a new generation snapshot"
            )

    def begin_generation(
        self,
        assembly_snapshot: Any,
        variant_name: str,
        corrections: tuple[AnyCorrection, ...],
        validate_source: Callable[[], "BoardSnapshot"],
    ) -> OutputAssemblySnapshot:
        """Freeze native assembly rows and allocate isolated output staging.

        The caller owns the assembly snapshot. Its ``validate_source`` reads
        the board again and returns it, or raises once the board no longer
        matches that snapshot. Matrix selection and cache contents are
        deliberately absent from this API.
        """
        if self.output_snapshot is not None:
            raise RuntimeError("A fabrication generation is already in progress")
        if variant_name not in {variant.name for variant in assembly_snapshot.variants}:
            raise ValueError(f"Output variant is unavailable: {variant_name!r}")
        self._check_corrections(corrections)
        board = validate_source()
        for prefix, extension in (("GERBER", "zip"), ("CPL", "csv"), ("BOM", "csv")):
            self._artifact_name(prefix, extension, variant_name)
        if variant_name:
            label = unicodedata.normalize(
                "NFC", _variant_filename_label(variant_name).casefold()
            )
            for variant in assembly_snapshot.variants:
                if (
                    variant.name != variant_name
                    and unicodedata.normalize(
                        "NFC", _variant_filename_label(variant.name).casefold()
                    )
                    == label
                ):
                    raise ValueError(
                        f"Variant {variant_name!r} collides with {variant.name!r} "
                        "in output filenames; rename one of them."
                    )
        shared_corrections = resolve_shared_corrections(
            assembly_snapshot, corrections, variant_name
        )
        include_without_lcsc = self.parent.settings.get("gerber", {}).get(
            "lcsc_bom_cpl", True
        )
        states = assembly_snapshot.for_variant(variant_name)
        self._warn_unnamed(state.row() for state in states)
        parts = sorted(
            (state for state in states if state.reference.strip()),
            key=lambda part: part.reference,
        )
        rows = [part.row() for part in parts]
        require_matching_copies(rows)
        self._log_artwork(rows)
        # A dict of references keeps their order and names a panel's copies once.
        groups: dict[tuple[str, str, str], dict[str, None]] = {}
        placements = []
        for part in parts:
            if part.component_id not in shared_corrections:
                raise ValueError(
                    f"Default component is unavailable for shared corrections: {part.reference}"
                )
            if (
                part.is_artwork
                or not part.pop
                or (not include_without_lcsc and not part.lcsc)
            ):
                continue
            component = board.get(part.component_id)
            package = library_item_name(component.footprint_lib_id)
            if part.bom:
                groups.setdefault((part.value, package, part.lcsc), {})[
                    part.reference
                ] = None
            if part.pos:
                placements.append(
                    cpl_row(
                        component,
                        board.aux_origin_nm,
                        shared_corrections[part.component_id],
                        (part.reference, part.value, package),
                    )
                )
        require_single_references(name for refs in groups.values() for name in refs)
        bom = tuple(
            BomGroup(value, tuple(refs), package, lcsc)
            for (value, package, lcsc), refs in sorted(groups.items())
        )
        geometry = placement_facts(board)
        validate_source()
        directory = TemporaryDirectory(prefix=".jlcpcb-generation-", dir=self.outputdir)
        gerberdir = str(Path(directory.name) / "gerber")
        try:
            Path(gerberdir).mkdir()
        except OSError:
            self._cleanup_directory(directory)
            raise
        output = OutputAssemblySnapshot(bom, tuple(placements))
        self._generation = _Generation(
            directory, output, validate_source, geometry, self.gerberdir
        )
        self.gerberdir = gerberdir
        self.variant_name = variant_name
        self.logger.info(
            "Preparing fabrication for variant %r", variant_name or "Default"
        )
        return output

    def validate_generation(self) -> None:
        """Reject native or physical changes before consuming a captured operation."""
        ordinary = getattr(self, "_ordinary_generation", None)
        if ordinary is not None:
            ordinary.validate_source()
        operation = getattr(self, "_generation", None)
        if operation is not None:
            if placement_facts(operation.validate_source()) != operation.geometry:
                raise RuntimeError(
                    "Board placement or auxiliary origin changed during generation; generate again"
                )

    def publish_generation(self) -> None:
        """Publish artifacts immediately, retaining raw plots until hook cleanup."""
        with self.generation_publication():
            pass

    def validate_publication(self) -> None:
        """Check the completed plots even when a dry run will discard them."""
        operation = self._generation
        if operation is None and (
            self._staging is None or self._ordinary_generation is None
        ):
            raise RuntimeError("No staged fabrication generation is in progress")
        self.validate_generation()
        if operation is not None and operation.view is not None:
            if operation.view.board_changed():
                raise RuntimeError(
                    "Board manufacturing data changed after plotting; generate again"
                )
            if operation.view.text_variables_changed():
                raise RuntimeError(
                    "Project text variables changed after plotting; generate again"
                )

    @contextmanager
    def generation_publication(self) -> Iterator[None]:
        """Retain previous artifacts until the caller's bookkeeping succeeds."""
        self.validate_publication()
        staged, final = self.get_staged_artifact_paths(), self.get_artifact_paths()
        pairs = [(Path(staged[key]), Path(final[key])) for key in final]
        if self._staging is not None and self._keep_plots:
            # Keep the private plot directory intact through the post-hook.
            target = Path(self.outputdir) / "gerber" / Path(final["gerber_zip"]).stem
            plots = collect_gerber_entries(Path(self.gerberdir))
            target.mkdir(parents=True, exist_ok=True)
            if {p.name for p in target.iterdir()} - {p.name for p in plots}:
                raise ValueError(
                    f"Use a clean plot directory to avoid stale files: {target}"
                )
            for path in plots:
                source = self._staging / path.name
                shutil.copyfile(path, source)
                pairs.append((source, target / path.name))
        with artifact_publication(pairs):
            yield

    def _cleanup_directory(self, directory: TemporaryDirectory) -> None:
        """Report leftover scratch files without masking failure or published success."""
        try:
            directory.cleanup()
        except OSError:
            self.logger.warning(
                "Could not remove temporary fabrication directory %s",
                directory.name,
                exc_info=True,
            )

    def abort_generation(self) -> None:
        """Detach captured state before discarding temporary work, even if cleanup fails."""
        operation, self._generation = self._generation, None
        if operation is not None:
            self.gerberdir = operation.original_gerberdir
            try:
                if operation.view is not None:
                    operation.view.close()
            finally:
                self._cleanup_directory(operation.directory)

    def get_report_board(self) -> Any:
        """Return the copy the variant is plotted from, for impedance's reports."""
        if self._generation is None:
            raise RuntimeError("No staged fabrication generation is in progress")
        return self._variant_view(self._generation).board

    def _plot_source(self) -> "BoardOutput":
        """Return what to plot: the variant's view, or else the open board."""
        self._require_output_snapshot()
        operation = getattr(self, "_generation", None)
        if operation is not None:
            return self._variant_view(operation)
        self.validate_generation()
        return self.backend

    def _variant_view(self, operation: _Generation) -> "BoardView":
        """Open the variant's view once, without switching the editor."""
        self.validate_generation()
        if operation.view is None:
            view = self.backend.board_view(self.variant_name)
            try:
                self.validate_generation()
            except BaseException:
                view.close()
                raise
            operation.view = view
        return operation.view

    def fill_zone_regions(self) -> list[EmptyCopperZone]:
        """Optionally refill, log completed teardrops, and return review findings."""
        # Refilling mutates the board, reporting does not, so only the refill is optional.
        refill = bool(self.parent.settings.get("gerber", {}).get("fill_zones", True))
        if refill:
            self.backend.refill_zones()
        regions = empty_copper_zones(
            self.backend.empty_zones(), refill_performed=refill
        )
        findings: list[EmptyCopperZone] = []
        for region in regions:
            if region.is_informational_teardrop:
                self.logger.info(
                    "Empty generated teardrop; KiCad marks it filled with "
                    "no refill required: %s; %s; %s; %s; %s",
                    region.label,
                    region.identity_text,
                    region.location_text,
                    region.dimensions_text,
                    region.fill_status_text,
                )
            else:
                findings.append(region)
        return findings

    def generate_geber(self, layer_count: Optional[int] = None) -> None:  # noqa: UP045
        """Generate Gerber files."""
        board = self._plot_source()
        settings = self.parent.settings.get("gerber", {})
        job = GerberJob(
            _gerber_layers(board.layers(), layer_count),
            plot_values=settings.get("plot_values", True),
            plot_references=settings.get("plot_references", True),
            subtract_mask_from_silk=settings.get("subtract_mask_from_silk", True),
        )

        # KiCad appends a trimmed layer suffix to the board stem. Its filename
        # sanitization substitutes ASCII characters without changing byte length.
        stem = Path(self.filename).stem
        for layer in job.layers:
            if len(f"{stem}-{layer.suffix.strip()}.gbr".encode()) > 255:
                raise ValueError(
                    f"Gerber filename for {layer.description} exceeds 255 bytes. "
                    "Shorten the board filename or custom layer name before generating."
                )

        # delete all existing files in the output directory first.
        # Only remove files: a subdirectory (e.g. a ".history" folder created
        # by an editor's local-history feature) would otherwise make
        # os.remove() raise PermissionError (WinError 5) on Windows /
        # IsADirectoryError on POSIX and abort generation.
        for f in os.listdir(self.gerberdir):
            path = os.path.join(self.gerberdir, f)
            if os.path.isfile(path):
                os.remove(path)

        board.export_gerbers(self.gerberdir, job)

    def generate_excellon(self) -> None:
        """Generate Excellon files."""
        self._plot_source().export_drill(self.gerberdir)
        self.logger.info("Finished generating Excellon files")

    def zip_gerber_excellon(self, extra_entries: Sequence[ArchiveEntry] = ()) -> Path:
        """Zip Gerber and Excellon files, ready for upload to JLCPCB."""
        self._require_output_snapshot()
        self.validate_generation()
        zip_path = Path(self.get_staged_artifact_paths()["gerber_zip"])
        entries = collect_gerber_entries(Path(self.gerberdir)) + tuple(extra_entries)
        build_archive(zip_path, entries)
        self.logger.info("Finished generating ZIP file %s", zip_path)
        return zip_path

    def generate_cpl(
        self,
        corrections: Optional[tuple[AnyCorrection, ...]] = None,  # noqa: UP045
    ) -> None:
        """Prepare every placement before opening the output file."""
        self.write_cpl(self.prepare_cpl(corrections))

    def prepare_cpl(
        self,
        corrections: Optional[tuple[AnyCorrection, ...]] = None,  # noqa: UP045
    ) -> tuple[tuple[Any, ...], ...]:
        """Capture placement rows from one complete immutable correction set.

        Direct calls read current storage; a supplied preflight tuple stays fixed
        for the operation. Unavailable or unresolved storage is rejected before
        touching the board or opening an existing output file.
        """
        self._require_output_snapshot()
        if self.output_snapshot is not None:
            self.validate_generation()
            return self.output_snapshot.cpl_rows
        if corrections is None:
            if self._staging is not None:
                raise ValueError("A saved-board export requires explicit corrections")
            snapshot = self.parent.library.read_correction_data()
            corrections = snapshot.corrections
            if corrections is None:
                problem = (
                    "Could not determine whether this project uses global or local corrections"
                    if snapshot.scope == "unknown"
                    else f"Corrections are unresolved in the active {snapshot.scope} database"
                )
                raise ValueError(
                    f"{problem} ({snapshot.db_path}). Open Corrections Manager "
                    "to repair or retry loading before generating fabrication files."
                )
        self._check_corrections(corrections)
        return self._cpl_rows(self.parent._read_board(), corrections)

    def _cpl_rows(
        self,
        board: "BoardSnapshot",
        corrections: tuple[AnyCorrection, ...],
    ) -> tuple[tuple[Any, ...], ...]:
        """Place every populated footprint, corrected by the user's rules."""
        return tuple(
            cpl_row(
                component,
                board.aux_origin_nm,
                match_correction(corrections, *identity, lcsc),
                identity,
            )
            for component, identity, lcsc in self._placed(board)
        )

    def _jlc_cpl(
        self,
        board: "BoardSnapshot",
        corrections: tuple[AnyCorrection, ...],
        checked: Mapping[str, "CheckedPart"],
    ) -> tuple[tuple[tuple[Any, ...], ...], tuple[tuple[str, CplPlacement], ...]]:
        """Place every populated footprint by JLC's footprint of its part, and say how.

        A part the check gives no turn is placed as it is without the check.
        """
        exact = self.parent.settings.get("jlcfootprint", {}).get("exact_origin", False)
        rows, placements = [], []
        for component, identity, lcsc in self._placed(board):
            part = checked[component.key]
            match = match_correction(corrections, *identity, lcsc)
            turn = part.rotation
            origin = part.origin if exact else None
            if turn is None:
                row = cpl_row(component, board.aux_origin_nm, match, identity)
            else:
                row = jlc_cpl_row(
                    component, board.aux_origin_nm, turn, origin, identity
                )
            rows.append(row)
            rule = match and Rule(
                match.correction.rotation, match.correction.offset, match.source
            )
            placement = CplPlacement.of(part, origin is not None, rule)
            placements.append((component.reference, placement))
        return tuple(rows), tuple(placements)

    def _placed(
        self, board: "BoardSnapshot"
    ) -> Iterator[tuple["ComponentRecord", tuple[str, str, str], str]]:
        """Yield every footprint the CPL places, by reference, from one read of the board.

        Each comes with its reference, value and footprint name and with its
        LCSC number. They are those its parts list row has, which the BOM takes
        too, so a rule for an LCSC number matches the number the BOM gives.
        """
        add_without_lcsc = self.parent.settings.get("gerber", {}).get(
            "lcsc_bom_cpl", True
        )
        for component in sorted(board.components, key=lambda item: item.reference):
            if component.default.dnp:
                self.logger.info(
                    "Component %s has 'Do not place' enabled: removing from CPL",
                    component.reference,
                )
                continue
            if not is_placed(component):
                continue
            part = part_facts(component)
            if part["is_artwork"] or (not add_without_lcsc and not part["lcsc"]):
                continue
            identity = part["reference"], part["value"], part["footprint"]
            yield component, identity, part["lcsc"]

    @staticmethod
    def _check_corrections(corrections: tuple[AnyCorrection, ...]) -> None:
        """Reject unresolved or mutable rules before capturing manufacturing rows."""
        if not isinstance(corrections, tuple) or any(
            not isinstance(correction, (Correction, LcscCorrection))
            for correction in corrections
        ):
            raise TypeError(
                "Expected an immutable tuple of Correction or LcscCorrection values"
            )

    def write_cpl(self, rows: tuple[tuple[Any, ...], ...]) -> None:
        """Validate captured source before writing its prepared placements."""
        self._require_output_snapshot()
        self.validate_generation()
        cpl_path = self.get_staged_artifact_paths()["cpl_csv"]
        with open(cpl_path, "w", newline="", encoding="utf-8") as csvfile:
            writer = csv.writer(csvfile, delimiter=",")
            writer.writerow(
                ["Designator", "Val", "Package", "Mid X", "Mid Y", "Rotation", "Layer"]
            )
            writer.writerows(rows)
        self.logger.info("Finished generating CPL file %s", cpl_path)

    def generate_bom(self) -> None:
        """Prepare every BOM group before opening the output file."""
        self.write_bom(self.prepare_bom())

    def prepare_bom(self) -> tuple[BomGroup, ...]:
        """Resolve current BOM groups before an output file can be truncated."""
        self._require_output_snapshot()
        if self.output_snapshot is not None:
            self.validate_generation()
            return self.output_snapshot.bom_groups
        return self._bom_groups(self.parent.store.read_all())

    def _bom_groups(self, parts: Sequence[dict[str, Any]]) -> tuple[BomGroup, ...]:
        """Group one board read's populated parts into the BOM's lines."""
        add_without_lcsc = self.parent.settings.get("gerber", {}).get(
            "lcsc_bom_cpl", True
        )
        require_single_references(
            part["reference"] for part in parts if is_in_bom(part, add_without_lcsc)
        )
        result = []
        for part in self.parent.store.read_bom_parts(parts):
            if not add_without_lcsc and not part["lcsc"]:
                self.logger.info(
                    "Component group %s has no assigned LCSC: removing from BOM",
                    part["refs"],
                )
                continue
            result.append(
                BomGroup(
                    part["value"],
                    tuple(part["refs"].split(",")),
                    part["footprint"],
                    part["lcsc"],
                )
            )
        return tuple(result)

    def write_bom(self, groups: tuple[BomGroup, ...]) -> None:
        """Plan every line from the groups, then validate their source and write.

        All catalog lookups finish first, so a failing one cannot truncate the
        previous BOM. The plan's warnings are logged: JLC's limit and the
        optional columns never block output.
        """
        self._require_output_snapshot()
        columns = None
        if self.parent.settings.get("gerber", {}).get(
            "bom_manufacturer_columns", False
        ):
            columns = self._manufacturer_columns(groups)
        plan = plan_bom(groups, columns)
        for warning in plan.warnings:
            self.logger.warning(warning)
        self.validate_generation()
        bom_path = self.get_staged_artifact_paths()["bom_csv"]
        with open(bom_path, "w", newline="", encoding="utf-8") as csvfile:
            writer = csv.writer(csvfile)
            writer.writerow(plan.header)
            writer.writerows(plan.lines)
        self.logger.info("Finished generating BOM file %s", bom_path)

    def _manufacturer_columns(
        self, groups: Iterable[BomGroup]
    ) -> dict[str, tuple[str, str]]:
        """Look up each LCSC number's manufacturer and MPN once in the parts catalog.

        Lookups use the window's warmed cache or the export's explicit catalog.
        A number the catalog lacks, or a catalog that is unavailable or
        failing, leaves blank cells. These optional columns document
        the parts, so they never block output. Each number is looked up in its
        canonical form, and its cells are keyed by every group's LCSC cell as
        written.
        """
        written = {group.lcsc for group in groups}
        codes = sorted(
            {code for code in map(normalize_lcsc, written) if is_lcsc_part(code)}
        )
        if not codes:
            return {}
        if self._staging is not None:
            lookup = self._lookup
        elif self.parent.is_catalog_available():
            lookup = partial(self.parent._catalog_get_part_details, strict=True)
        else:
            lookup = None
        if lookup is None:
            self.logger.warning(
                "Parts catalog is unavailable; BOM Manufacturer and MPN left blank"
            )
            return {}
        found = {}
        for code in codes:
            try:
                details = lookup(code)
            except (sqlite3.Error, OSError) as error:
                self.logger.warning(
                    "Parts catalog lookup failed at %s; it and later BOM "
                    "Manufacturer and MPN cells are left blank: %s",
                    code,
                    error,
                )
                break
            if details:
                found[code] = (
                    _single_line(details.get("manufacturer")),
                    _single_line(details.get("part_no")),
                )
        return {
            lcsc: found[normalize_lcsc(lcsc)]
            for lcsc in written
            if normalize_lcsc(lcsc) in found
        }

    def get_part_consistency_warnings(self) -> dict[str, dict[str, list[str]]]:
        """Find LCSC numbers assigned to parts with different values.

        Returns each such number with its values, and each value with the
        references that carry it. Empty when every number has one value.
        """
        lcsc_numbers: dict[str, dict[str, list[str]]] = {}
        self.validate_generation()
        if self.output_snapshot is None:
            parts = self.parent.store.read_bom_parts()
        else:
            parts = [
                {
                    "value": group.comment,
                    "refs": ",".join(group.references),
                    "lcsc": group.lcsc,
                }
                for group in self.output_snapshot.bom_groups
            ]
        for item in parts:
            if not item["lcsc"]:
                continue
            values = lcsc_numbers.setdefault(item["lcsc"], {})
            values.setdefault(item["value"], []).extend(item["refs"].split(","))
        return {key: value for key, value in lcsc_numbers.items() if len(value) > 1}

"""One run of Generate: check the board, then write and publish its files.

``PluginSession.open_generation`` makes a ``Generation`` for each run. The
view calls its steps in order, from ``begin`` to ``run_post_hook``, and
``end`` however the run went. Two things are the user's to decide: what the
checks found, and what to do when the pre-generate hook fails. The step that
finds one returns it, and the step after it takes the user's choice as an
argument, and refuses to go on without it. No file is made until ``resume``,
the step after the hook, has succeeded.

While JLC's footprints place the parts (``uses_footprints``), a third comes
before these: ``gather_footprints`` asks for those not at hand, and the user
can wait for them or have ``begin`` go on without.

While controlled impedance is on, the ZIP gets the order form and the report of
its reviewed traces. ``check_impedance`` checks the review. ``resume`` and
``archive`` check it again before the files are made and zipped, and ``publish``
before a variant's files replace the last ones. An ImpedanceStorageError from one
of the four says that impedance's settings could not be read. The view can take
that step again, after ``omit_impedance`` if the user would rather do without the
reports. ``plot``, which renders them, can't be taken again: there the error
stops the run.

An error that stops a run is raised, for the view to show with the name of
the step it stopped in, ``Steps.current``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
import logging
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
from typing import TYPE_CHECKING, Any, Optional, Protocol, TypeVar

from ..fabrication_archive import ArchiveEntry, remove_directory
from ..generate_hooks import HookRunResult, run_configured_hook
from ..generation_review import (
    Finding,
    empty_zone_findings,
    jlc_placement_findings,
    needs_review,
    passive_value_findings,
    placeholder_findings,
    value_mismatch_findings,
    variants_not_checked_finding,
)
from ..jlcfootprint.report import grouped, summary_lines
from ..lcsc import Lcsc

if TYPE_CHECKING:
    from ..copper_zones import EmptyCopperZone
    from ..correction_data import AnyCorrection
    from ..fabrication import Fabrication, OutputAssemblySnapshot
    from ..jlcfootprint.controller import CheckedPart, Waiting
    from ..kicad_backend import BoardSnapshot, BoardView
    from .notify import Notifier
    from .session import PluginSession
    from .variants import VariantSession

logger = logging.getLogger(__name__)

_Result = TypeVar("_Result")


class Steps:
    """Tell the view each step of a long operation as it starts and ends.

    ``current`` is the last step started, which names the place an error
    stopped the operation.
    """

    def __init__(self, notifier: Notifier) -> None:
        self._notifier = notifier
        self.current = "initialization"

    def run(
        self, description: str, function: Callable[..., _Result], *args: Any
    ) -> _Result:
        """Call ``function`` as the step ``description`` names, and time it."""
        self.current = description
        self._notifier.progress(f"{description}...")
        start = time.perf_counter()
        result = function(*args)
        elapsed = time.perf_counter() - start
        self._notifier.progress(f"{description} done ({elapsed:.1f}s)")
        return result


class ImpedanceReports(Protocol):
    """The files impedance adds to the ZIP."""

    @property
    def workbook(self) -> Path:
        """The order form for JLCPCB."""
        ...

    @property
    def html_report(self) -> Path:
        """The report of the reviewed traces."""
        ...


class ImpedanceReview(Protocol):
    """The saved controlled-impedance review of a board, and its reports.

    A plan is what the review covers, which only impedance looks into, as it does
    into the appearance its reports were rendered with. ``preflight`` and the two
    ``verify`` methods after it read the saved settings afresh. Every method raises
    for a board, settings or images the review isn't for, and all but
    ``verify_omission`` raise impedance's storage error when the project's database
    can't be read.
    """

    def preflight(self, layer_count: Optional[int]) -> Optional[Any]:
        """Check the review, and return what it covers; None while impedance is off."""
        ...

    def verify_current(self, plan: Any, layer_count: Optional[int]) -> None:
        """Check that the review is still ``plan``."""
        ...

    def verify_disabled(self) -> None:
        """Check that impedance is still off, as ``preflight`` found it."""
        ...

    def verify_omission(self) -> None:
        """Check only the board, for a run that leaves the reports out."""
        ...

    def verify_output(
        self, plan: Any, view: BoardView, layer_count: Optional[int]
    ) -> None:
        """Check that the view of a variant is what was reviewed."""
        ...

    def render_reports(
        self, plan: Any, view: Optional[BoardView], directory: Path
    ) -> ImpedanceReports:
        """Write the order form and the report of the view, or of the open board."""
        ...

    def verify_report_captures(
        self, plan: Any, reports: Any, view: Optional[BoardView]
    ) -> None:
        """Check that the images in what it rendered still show the board."""
        ...


def fill_zones(
    steps: Steps, fabrication: Fabrication, settings: Mapping[str, Any]
) -> list[EmptyCopperZone]:
    """Fill the copper zones, if the settings say so, and list the empty ones."""
    refill = settings.get("gerber", {}).get("fill_zones", True)
    return steps.run(
        "Filling copper zones" if refill else "Checking copper zone fills",
        fabrication.fill_zone_regions,
    )


class Generation:
    """One run of Generate, for the board or for its output variant.

    ``variants`` is the variant matrix's session, None on a board without
    variants. ``impedance`` is the board's controlled-impedance review; a run
    without it makes no reports. ``run_drc`` returns what the design rule check
    found.
    """

    def __init__(
        self,
        session: PluginSession,
        fabrication: Fabrication,
        variants: Optional[VariantSession],
        *,
        impedance: Optional[ImpedanceReview] = None,
        run_drc: Callable[[], list[Finding]],
    ) -> None:
        self.steps = Steps(session.notifier)
        self.findings: list[Finding] = []
        # Whether JLC's footprints place the parts, and the correction rules only the rest.
        self.uses_footprints = variants is None and session.footprints.wanted
        self._session = session
        self._fabrication = fabrication
        self._variants = variants
        self._impedance = impedance
        self._run_drc = run_drc
        self._begun = self._resumed = False
        self._skip_footprints = False
        self._output: OutputAssemblySnapshot
        self._pre_hook: HookRunResult
        self._placeholders: Optional[int] = None
        self._generation_count = 0
        # What impedance's review covers, and for how many copper layers; None
        # while impedance is off or left out.
        self._plan: Optional[Any] = None
        self._layer_count: Optional[int] = None
        self._omitted = False
        # Its reports, the view of a variant they show, and the ZIP with them.
        self._reports: Optional[ImpedanceReports] = None
        self._report_view: Optional[BoardView] = None
        self._report_files: Optional[TemporaryDirectory[str]] = None
        self._reports_archived = False

    def gather_footprints(self) -> None:
        """Check the board's parts against JLC's footprints, asking for those not at hand.

        ``waiting_for_footprints`` then says what has not arrived.
        """
        self.steps.run("Checking JLC's footprints", self._session.footprints.gather)

    def waiting_for_footprints(self) -> Waiting:
        """Return which of the parts to place still wait for JLC's footprint."""
        return self._session.footprints.waiting()

    def begin(
        self,
        corrections: tuple[AnyCorrection, ...],
        *,
        skip_footprints: bool = False,
    ) -> None:
        """Capture what the BOM and CPL list, and refuse edits until ``end``.

        ``skip_footprints`` is the user's choice about JLC's footprints that
        have not arrived; without it they stop the run here. Raise RuntimeError
        while another run is between the two.
        """
        self._skip_footprints = skip_footprints
        self._output = self.steps.run(
            "Preparing placement data", self._capture, corrections
        )

    def _parts_store(self) -> Any:
        """Return the parts store, which the view drops when it can't be trusted."""
        store = self._session.store
        if store is None:
            raise RuntimeError("Part assignments became unavailable during generation")
        return store

    def _capture(
        self, corrections: tuple[AnyCorrection, ...]
    ) -> OutputAssemblySnapshot:
        if self._session.generating:
            raise RuntimeError("Generate is already running")
        self._parts_store()  # the view can have dropped it during the wait
        self._session.generating = self._begun = True
        if self.uses_footprints:
            return self._fabrication.begin_ordinary_generation(corrections, self._judge)
        if self._variants is None:
            return self._fabrication.begin_ordinary_generation(corrections)
        snapshot, variant = self._variants.begin_generation()
        return self._fabrication.begin_generation(
            snapshot, variant, corrections, self._variants.validate_generation
        )

    def _judge(self, board: BoardSnapshot) -> dict[str, CheckedPart]:
        """Return the footprint check's verdicts on the board the CPL is made from."""
        checked, waiting = self._session.footprints.judge(board)
        if waiting.references and not self._skip_footprints:
            raise RuntimeError(
                f"JLC's footprints of {', '.join(waiting.references)} have not "
                "arrived. Generate again to wait for them."
            )
        return checked

    # Checks

    def check(self) -> None:
        """Check the parts and the order-number placeholder, and fill the zones."""
        if self.uses_footprints:
            self.findings += self.steps.run(
                "Reviewing the rotations from JLC's footprints",
                self._placement_findings,
            )
        elif self._session.footprints.wanted:
            self.findings.append(variants_not_checked_finding())
        self.findings += value_mismatch_findings(
            self.steps.run(
                "Checking part consistency",
                self._fabrication.get_part_consistency_warnings,
            )
        )
        self.findings += self.steps.run(
            "Checking passive part values",
            passive_value_findings,
            self._output.bom_groups,
            self._catalog_facts,
        )
        if self._session.settings.get("general", {}).get("order_number"):
            self._placeholders = self.steps.run(
                "Checking order/serial placeholders",
                self._session.count_order_number_placeholders,
            )
            self.findings += placeholder_findings(self._placeholders)
        self.findings += empty_zone_findings(
            fill_zones(self.steps, self._fabrication, self._session.settings)
        )

    def _placement_findings(self) -> list[Finding]:
        """Log how each part is placed, and return what the user should know of it."""
        groups = grouped(self._output.jlc_placements)
        for line in summary_lines(groups):
            logger.info("JLC footprint check: %s", line)
        return jlc_placement_findings(groups)

    def _catalog_facts(self, code: str) -> Optional[dict[str, Any]]:
        """Return the catalog's facts for a part, None while it can't be asked.

        A part read before Update library started is still known during it.
        """
        catalog = self._session.catalog
        details: dict[str, Any] = {}
        part = Lcsc.parse(code)
        if part is not None:
            try:
                details = catalog.part_details(part)
            except (sqlite3.Error, OSError) as error:
                logger.warning("Unable to read catalog part %s: %s", part, error)
        if not details and (not catalog.available() or catalog.updating()):
            return None
        return details

    def check_drc(self) -> list[Finding]:
        """Run the design rule check; return what every check found.

        ``needs_review`` says whether the user has to decide about them.
        """
        self.findings += self.steps.run("Running pre-export DRC check", self._run_drc)
        return self.findings

    # Controlled impedance

    def check_impedance(self, layer_count: Optional[int]) -> bool:
        """Check the review of the board as it is now; return if there is one.

        Without one impedance is off, and has to stay off during the run.
        ``layer_count`` is as for ``plot``. The zones must be filled by now, as
        they are for the review.
        """
        if self._impedance is None or self._omitted:
            return False
        self._layer_count = layer_count
        self._plan = self.steps.run(
            "Checking controlled-impedance configuration",
            self._impedance.preflight,
            layer_count,
        )
        return self._plan is not None

    def omit_impedance(self) -> None:
        """Leave impedance's reports out of this run, as the user chose.

        This is for settings that can't be read. They are kept as they are, and
        the run goes on checking that the board is still the one they are for.
        """
        if self._impedance is None:
            return
        self._impedance.verify_omission()
        self._omitted = True
        self._plan = self._reports = None
        logger.warning(
            "User explicitly chose generation without impedance workbook and "
            "HTML report this time; saved settings were preserved."
        )

    def _verify_impedance(self, when: str, captures_when: str = "") -> None:
        """Check the review again, or that impedance is still off or left out.

        ``when`` tells the view at what point of the run, ``captures_when`` that
        of the reports' images, once there are any.
        """
        if self._impedance is None:
            return
        if self._omitted:
            self._impedance.verify_omission()
        elif self._plan is None:
            self.steps.run(
                f"Checking controlled impedance remains disabled {when}",
                self._impedance.verify_disabled,
            )
        else:
            self.steps.run(
                f"Validating controlled-impedance review {when}",
                self._impedance.verify_current,
                self._plan,
                self._layer_count,
            )
            if self._reports is not None:
                self.steps.run(
                    f"Validating controlled-impedance captures {captures_when}",
                    self._impedance.verify_report_captures,
                    self._plan,
                    self._reports,
                    self._report_view,
                )

    def _render_reports(self) -> None:
        """Render the reports of the board, or of the view, just plotted."""
        if self._impedance is None or self._plan is None:
            return
        if self._variants is not None:
            self._report_view = self.steps.run(
                "Preparing controlled-impedance output board",
                self._fabrication.get_report_view,
            )
            self.steps.run(
                "Validating controlled-impedance output variant",
                self._impedance.verify_output,
                self._plan,
                self._report_view,
                self._layer_count,
            )
        self._report_files = TemporaryDirectory(prefix="jlcpcb-impedance-export-")
        self._reports = self.steps.run(
            "Generating controlled-impedance workbook and HTML report",
            self._impedance.render_reports,
            self._plan,
            self._report_view,
            Path(self._report_files.name),
        )

    # Output

    def run_pre_hook(self, *, generate_anyway: bool = False) -> HookRunResult:
        """Run the user's pre-generate hook, if there is one.

        ``generate_anyway`` is the user's choice about findings that need
        one; without it they stop the run here.
        """
        if needs_review(self.findings) and not generate_anyway:
            raise RuntimeError("Review the findings before generating")
        if self._placeholders is None:
            # Only the hooks need it here, but a count that fails is still
            # reported as this step.
            self._placeholders = self.steps.run(
                "Counting order/serial placeholders",
                self._session.count_order_number_placeholders,
            )
        self._generation_count = self._parts_store().get_generation_count()
        self._pre_hook = self._run_hook("pre")
        return self._pre_hook

    def resume(self, *, ignore_failed_hook: bool = False) -> None:
        """Go on after the pre-generate hook, unless the board has changed.

        ``ignore_failed_hook`` is the user's choice about a hook that failed;
        without it the failure stops the run here.
        """
        self._resumed = False
        if not self._pre_hook.succeeded and not ignore_failed_hook:
            raise RuntimeError("The pre-generate hook failed")
        self._fabrication.validate_generation()
        self._verify_impedance("after board preparation")
        self._resumed = True

    def _require_resumed(self) -> None:
        """Stop a caller that passed over ``resume``, or went on after it failed."""
        if not self._resumed:
            raise RuntimeError(
                "Generate has not been resumed after its pre-generate hook"
            )

    def plot(self, layer_count: Optional[int]) -> None:
        """Plot the Gerber files, write the drill files, and render the reports.

        ``layer_count`` is the number of copper layers to order, None for
        the board's own.
        """
        self._require_resumed()
        self.steps.run(
            "Plotting Gerbers", self._fabrication.generate_geber, layer_count
        )
        self.steps.run(
            "Generating Excellon drill/map files", self._fabrication.generate_excellon
        )
        self._render_reports()

    def archive(self) -> None:
        """Zip the plotted files, with impedance's reports, for upload."""
        self._require_resumed()
        self._verify_impedance(
            "before Gerber archive"
            if self._reports is None
            else "after report rendering",
            "before archive",
        )
        reports: Sequence[ArchiveEntry] = ()
        if self._reports is not None:
            reports = [
                ArchiveEntry(path, path.name)
                for path in (self._reports.workbook, self._reports.html_report)
            ]
        self.steps.run(
            "Creating Gerber archive (.zip)",
            self._fabrication.zip_gerber_excellon,
            reports,
        )
        self._reports_archived = bool(reports)

    def write_parts(self) -> None:
        """Write the CPL and the BOM from what ``begin`` captured."""
        self._require_resumed()
        self.steps.run(
            "Generating placement file (CPL)",
            self._fabrication.write_cpl,
            self._output.cpl_rows,
        )
        self.steps.run("Generating BOM", self._fabrication.generate_bom)

    def publish(self) -> None:
        """Count the generation, and put a variant's files in their final place."""
        self._require_resumed()
        if self._variants is None:
            self.steps.run("Updating the generation count", self._count_generation)
        else:
            self._check_publication()
            self.steps.run("Publishing fabrication files", self._publish_files, True)

    def _count_generation(self) -> None:
        """Count a generation whose files are already in their final place."""
        store = self._parts_store()
        self._fabrication.validate_generation()
        self._generation_count = store.increment_generation_count()

    def _check_publication(self) -> None:
        """Check impedance for the last time, before the last run's files go."""
        if self._impedance is None or not self._omitted:
            self._verify_impedance("before publication", "before publication")
            return
        if self._reports_archived:
            self.steps.run(
                "Rebuilding Gerber archive without impedance reports",
                self._fabrication.zip_gerber_excellon,
            )
            self._reports_archived = False
        self.steps.run(
            "Validating PCB identity after report omission",
            self._impedance.verify_omission,
        )

    def validate_publication(self) -> None:
        """Check a staged bundle as ``publish_staged`` does, for a dry run."""
        self._require_resumed()
        self._check_publication()
        self._fabrication.validate_publication()

    def publish_staged(self, *, record_generation: bool = True) -> None:
        """Publish a staged bundle and optionally commit the counter with it."""
        self._require_resumed()
        self._check_publication()
        self._publish_files(record_generation)

    def _publish_files(self, record_generation: bool) -> None:
        """Put the staged files in their final place, with the count."""
        if not record_generation:
            self._fabrication.publish_generation()
            return
        store = self._parts_store()
        with (
            store.generation_publication_lock(),
            ExitStack() as publication,
            store.generation_counter_transaction(
                expected_count=self._generation_count
            ) as generation_count,
        ):
            publication.enter_context(self._fabrication.generation_publication())
        self._generation_count = generation_count

    def run_post_hook(self) -> HookRunResult:
        """Run the user's post-generate hook, if there is one."""
        self._require_resumed()
        return self._run_hook("post")

    def _run_hook(self, stage: str) -> HookRunResult:
        """Run one of the user's hooks, telling it about this generation."""
        self._session.check_board()
        fabrication = self._fabrication
        artifacts = fabrication.get_artifact_paths()
        environment = {
            "JLCPCB_HOOK_STAGE": stage,
            "JLCPCB_BOARD_PATH": self._session.backend.info().file_name,
            "JLCPCB_PROJECT_DIR": fabrication.path,
            "JLCPCB_OUTPUT_DIR": fabrication.outputdir,
            "JLCPCB_GERBER_DIR": fabrication.gerberdir,
            "JLCPCB_GENERATION_COUNT": str(self._generation_count),
            "JLCPCB_PLACEHOLDER_COUNT": str(self._placeholders),
            "JLCPCB_ARTIFACT_GERBER_ZIP": artifacts["gerber_zip"],
            "JLCPCB_ARTIFACT_BOM_CSV": artifacts["bom_csv"],
            "JLCPCB_ARTIFACT_CPL_CSV": artifacts["cpl_csv"],
        }
        if self._variants is not None:
            variant = self._variants.output_variant
            environment["JLCPCB_VARIANT"] = variant
            environment["JLCPCB_VARIANT_LABEL"] = self._variants.variant_label(variant)
        return run_configured_hook(
            stage=stage,
            hooks_settings=self._session.settings.get("hooks", {}),
            env_updates=environment,
            working_dir=fabrication.path,
            logger=logger,
        )

    def end(self) -> None:
        """Let go of what ``begin`` captured, and accept edits again.

        A variant's files that were not published are removed. A run that
        never began has nothing to let go of, and leaves another one alone.
        """
        with ExitStack() as cleanup:
            # Goes last, so that nothing it raises keeps the session locked.
            if self._report_files is not None:
                cleanup.callback(remove_directory, self._report_files)
            if not self._begun:
                return
            self._session.generating = self._begun = False
            if self._variants is None:
                self._fabrication.end_ordinary_generation()
                return
            cleanup.callback(self._variants.end_generation)
            self._fabrication.abort_generation()

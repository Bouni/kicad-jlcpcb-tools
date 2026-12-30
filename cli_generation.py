"""Drive the editor's generation operation from a saved project, without dialogs."""

from __future__ import annotations

from argparse import Namespace
from collections.abc import Callable, Sequence
from contextlib import ExitStack, closing
import hashlib
import logging
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from typing import Any, Optional

from .app.notify import Notice
from .app.session import PluginSession
from .app.variants import VariantSession
from .cli_checks import erc_inputs, run_checks
from .core.file_lock import file_lock
from .correction_data import AnyCorrection
from .fabrication import Fabrication, FabricationInputs
from .fabrication_archive import ArchiveEntry
from .generate_hooks import format_hook_error
from .generation_review import (
    Finding,
    Severity,
    command_line_not_checked_finding,
    needs_review,
)
from .impedance.integration import ImpedanceExport
from .lcsc import Lcsc
from .legacy_part_migration import missing_legacy_assignments
from .library import load_generation_corrections
from .parts_catalog import open_catalog
from .plugin import open_board
from .store import Store
from .variant.store import VariantStore

_LOG = logging.getLogger(__name__)


class _Console:
    """Send the application session's messages to stderr."""

    def notice(self, notice: Notice) -> None:
        """Turn a blocking notification into a failed command."""
        if notice.blocking:
            raise RuntimeError(notice.text) from notice.error
        _LOG.warning("%s", notice.text)

    def progress(self, text: str) -> None:
        """Log each named generation step."""
        _LOG.info("%s", text)


class _Catalog:
    """Provide only the selected catalog, without using the editor's preferences."""

    def __init__(self, lookup: Optional[Callable[[str], dict[str, Any]]]) -> None:
        self.lookup = lookup

    def available(self) -> bool:
        """Report whether a database was supplied."""
        return self.lookup is not None

    def updating(self) -> bool:
        """Keep the catalog read-only for the entire run."""
        return False

    def part_details(self, part: Lcsc) -> dict[str, Any]:
        """Look up one canonical part number."""
        return self.lookup(str(part)) if self.lookup else {}

    def part_preference(self, footprint: str, value: str) -> None:
        """Use assignments from the board alone."""
        return None

    def save_part_preferences(self, preferences: Sequence[tuple[str, str, str]]) -> int:
        """Prevent a batch run from remembering assignments."""
        raise RuntimeError("Part preferences are read-only during generation.")

    def forget_part_preferences(
        self, preferences: Sequence[tuple[str, str, str]]
    ) -> int:
        """Prevent a batch run from deleting remembered assignments."""
        raise RuntimeError("Part preferences are read-only during generation.")


def _digest(path: Path) -> Optional[bytes]:
    """Detect edits to a saved source, including creation of optional files."""
    try:
        return hashlib.sha256(path.read_bytes()).digest()
    except FileNotFoundError:
        return None


def _open_project(
    session: PluginSession, args: Namespace
) -> tuple[FabricationInputs, Optional[VariantSession]]:
    """Select a saved assembly for this run without changing editor preferences."""
    project = str(args.board.parent)
    inputs = FabricationInputs(session.settings, session.read_board, session.held_board)
    variants = None
    if session.backend.info().has_variants:
        inputs.store = VariantStore(session, project, session.backend)
        variants = session.open_variants(inputs.store)
    else:
        inputs.store = Store(inputs, project)
    session.store = inputs.store
    if args.variant == "Default" and (
        variants is None
        or not any(item.name == "Default" for item in variants.snapshot.variants)
    ):
        args.variant = ""
    if variants is not None:
        variants.output_variant = args.variant
    elif args.variant:
        raise ValueError(f"Output variant is unavailable: {args.variant!r}")
    return inputs, variants


def _legacy_findings(
    session: PluginSession, variants: Optional[VariantSession]
) -> list[Finding]:
    """Warn about missing numbers without attempting the editor's recovery."""
    dbfile = session.store.dbfile
    missing = None
    if variants is not None:
        missing = {
            part.component_id
            for part in variants.snapshot.for_variant(variants.output_variant)
            if part.pop and part.bom and part.assignment.status == "missing"
        }
    matches = missing_legacy_assignments(dbfile, session.held_board(), missing)
    if not matches:
        return []
    return [
        Finding(
            Severity.WARNING,
            "Legacy assignments",
            "Some BOM parts have a legacy LCSC number missing from the saved PCB.",
            f"Open JLCPCB Tools, review the assignments and save the PCB before releasing. "
            f"Matches in {dbfile}: "
            + ", ".join(f"{ref} ({code})" for ref, code in matches),
            tuple(ref for ref, _ in matches),
        )
    ]


def _review(findings: Sequence[Finding], allow_warnings: bool) -> None:
    """Report all findings before applying the unattended review policy."""
    for finding in findings:
        log = _LOG.info if finding.severity == Severity.INFO else _LOG.warning
        log(
            "%s: %s%s",
            finding.check,
            finding.title,
            "\n" + finding.detail if finding.detail else "",
        )
    if any(item.severity == Severity.ERROR for item in findings):
        raise RuntimeError("Resolve the reported errors before generating.")
    if needs_review(findings) and not allow_warnings:
        raise RuntimeError("Review the warnings or accept them with --allow-warnings.")


def generate_board(args: Namespace, settings: dict[str, Any]) -> None:
    """Keep the board, catalog, plots and approvals alive through publication."""
    schematic = erc_inputs(args.schematic)
    inputs = {
        args.board,
        args.board.with_suffix(".kicad_pro"),
        args.board.with_suffix(".kicad_dru"),
        *schematic,
    }
    if settings["gerber"]["force_drc"]:
        inputs.add(args.board.parent / "fp-lib-table")
    sources = {path: _digest(path) for path in inputs}
    output = None if args.check_only else args.output_dir
    if output is not None:
        output.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        directory = Path(
            stack.enter_context(TemporaryDirectory(prefix=".jlcpcb-", dir=output))
        )
        catalog = (
            stack.enter_context(open_catalog(args.catalog)) if args.catalog else None
        )
        backend = stack.enter_context(open_board(args.board))
        session = PluginSession(backend, _Console(), _Catalog(catalog))
        # The footprint check asks EasyEDA and keeps the answers in the editor's data
        # folder. A command-line run works offline and without that folder, so the
        # placement corrections decide.
        session.settings = {**settings, "jlcfootprint": {}}
        if not args.run_hooks:
            session.settings["hooks"] = {}
        project, variants = _open_project(session, args)
        db = Path(session.store.dbfile)

        def read_corrections() -> tuple[AnyCorrection, ...]:
            return load_generation_corrections(
                db, args.global_db, no_corrections=args.no_corrections
            )

        corrections = read_corrections()

        def check_inputs() -> None:
            for path, digest in sources.items():
                if _digest(path) != digest:
                    raise RuntimeError(f"Input changed during generation: {path}")
            if read_corrections() != corrections:
                raise RuntimeError("Placement corrections changed during generation.")
            if _legacy_findings(session, variants) != legacy:
                raise RuntimeError("Legacy assignments changed during generation.")

        fabrication = Fabrication(
            project,
            backend,
            directory=directory,
            destination=output,
            keep_plots=args.keep_plots,
            lookup=catalog,
        )
        run = session.open_generation(
            fabrication,
            variants,
            count_placeholders=backend.count_order_number_placeholders,
            run_drc=lambda: run_checks(
                backend, args.board, schematic, drc=settings["gerber"]["force_drc"]
            ),
        )
        stack.callback(run.end)
        impedance = stack.enter_context(
            closing(
                ImpedanceExport.for_project(
                    session, db, args.variant if variants else None
                )
            )
        )
        run.begin(corrections)
        run.check()
        legacy = _legacy_findings(session, variants)
        run.findings.extend(legacy)
        if settings["jlcfootprint"].get("enabled"):
            run.findings.append(command_line_not_checked_finding())
        plan = impedance.preflight(args.layers)
        if args.require_impedance and plan is None:
            raise RuntimeError(
                f"No enabled controlled-impedance review for this PCB in {db}."
            )
        _review(run.check_drc(), args.allow_warnings)
        pre = run.run_pre_hook(generate_anyway=args.allow_warnings)
        if not pre.succeeded:
            raise RuntimeError(f"Pre-generate hook failed: {format_hook_error(pre)}")
        run.resume()
        if args.run_hooks:
            check_inputs()

        reports = None

        def verify() -> None:
            """Reject edits to the saved intent, including a concurrent enable."""
            if plan is None:
                impedance.verify_disabled()
            else:
                impedance.verify_current(plan, args.layers)
                if reports is not None:
                    impedance.verify_export(plan, reports)

        verify()
        run.plot(args.layers)
        entries = ()
        if plan is not None:
            reports = impedance.export_reports(
                plan, fabrication, args.layers, directory
            )
            entries = tuple(
                ArchiveEntry(path, path.name)
                for path in (reports.workbook, reports.html_report)
            )
        verify()
        run.archive(entries)
        run.write_parts()
        check_inputs()
        verify()
        sys.stdout.write(
            f"Variant: {args.variant or 'Default'}. Controlled impedance: {'enabled' if plan else 'disabled'}.\n"
        )
        if args.check_only:
            fabrication.validate_publication()
            sys.stdout.write("Checks passed. No files published.\n")
            return
        # Separate checkouts can target the same release folder. Protect the
        # complete bundle through rollback and any post-hook reading the files.
        with file_lock(
            output / ".jlcpcb-generation.lock",
            timeout=0,
            timeout_message=f"Another process is publishing files to {output}.",
        ):
            run.publish_staged(record_generation=args.record_generation)
            for path in fabrication.get_artifact_paths().values():
                sys.stdout.write(f"{path}\n")
            post = run.run_post_hook()
        if not post.succeeded:
            raise RuntimeError(
                f"Post-generate hook failed (files already published): {format_hook_error(post)}"
            )

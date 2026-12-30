"""Variant output freezes native values and publishes complete artifact sets.

Real plotter checks additionally require KICAD_JLCPCB_NATIVE_TESTS=1 in a desktop
session with pcbnew and wx available. They use disposable projects and do not
exercise PCB Editor undo or dirty state.
"""

from contextlib import ExitStack, closing
import csv
from dataclasses import replace
from functools import partial
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
from typing import Any, Optional
from unittest.mock import MagicMock
from zipfile import ZipFile

import pytest

__all__ = ["window_ui"]

import fabrication_archive
import generate_hooks
from tests.fabrication_test_support import (
    make_exporter,
    make_footprint,
    mm,
    modules as fabrication_modules,
)
from tests.native_kicad_support import (
    native_bindings as kicad_bindings,
    native_runtime as kicad_runtime,
    requires_native_plotting,
)
from tests.native_window_support import window_ui
from tests.variant_model_test_support import Snapshot, State
from tests.variant_native_support import assembly

modules = fabrication_modules
native_bindings = kicad_bindings
native_runtime = kicad_runtime


@pytest.fixture
def runtime(modules: SimpleNamespace, tmp_path: Path) -> SimpleNamespace:
    """Construct the real exporter over one placed footprint and a stale cache."""
    exporter = make_exporter(modules, tmp_path, _placed("R1"))
    parent = exporter.parent
    parent.store, parent.library = MagicMock(), MagicMock()
    parent.board.aux_origin_nm = mm(1, 2)
    return SimpleNamespace(
        exporter=exporter,
        modules=modules,
        board=parent.board,
        footprint=parent.board.footprints[0],
        parent=parent,
    )


def _placed(reference: str, side: str = "top", angle: float = 0) -> Any:
    """Place a footprint; its UUID is its reference, as ``part``'s component ID is."""
    footprint = make_footprint(reference, side, angle, mm(10, 20))
    footprint.uuid = reference
    return footprint


def part(reference: str = "R1", **changes: Any) -> assembly.ComponentVariantState:
    """Represent resolved native state; all inclusion flags are positive."""
    values = {
        "value": "Variant device",
        "lcsc": "C999",
        "footprint": "Package:Device",
    }
    values.update(changes)
    return State(reference, reference, "A", **values)


def snapshot(
    *parts: assembly.ComponentVariantState,
    default_parts: Optional[tuple[assembly.ComponentVariantState, ...]] = None,  # noqa: UP045
    variants: tuple[str, ...] = ("", "A", "B"),
) -> assembly.BoardVariantSnapshot:
    """Expose the snapshot contract without a mutable active-variant store."""
    return Snapshot(
        tuple(
            replace(part, variant_name=name)
            for name in variants
            for part in (
                default_parts if name == "" and default_parts is not None else parts
            )
        )
    )


def _no_view(variant: str) -> Any:
    """Fail a test that plots without saying from which view."""
    pytest.fail(f"Variant {variant!r} was plotted")


def begin(
    runtime: SimpleNamespace, *parts: assembly.ComponentVariantState, **kwargs: Any
) -> None:
    """Freeze one explicit output context.

    Its source validation reads the board, as the variant session's does.
    ``board_view`` stands in for the backend's.
    """
    runtime.exporter.backend.board_view = kwargs.pop("board_view", _no_view)
    runtime.exporter.begin_generation(
        snapshot(
            *(parts or (part(),)),
            default_parts=kwargs.pop("default_parts", None),
            variants=kwargs.pop("variants", ("", "A", "B")),
        ),
        kwargs.pop("variant_name", "A"),
        kwargs.pop("corrections", ()),
        kwargs.pop("validate_source", runtime.parent._read_board),
    )


def stage_artifacts(exporter: Any, marker: bytes = b"new") -> None:
    """Create all three files in the private generation directory."""
    for path in exporter.get_staged_artifact_paths().values():
        Path(path).write_bytes(marker)


@pytest.mark.parametrize("variant_name", ["", "A"])
@pytest.mark.parametrize(
    "side,angle,expected",
    [("top", 0, (10, -20, 90)), ("bottom", 90, (7, -17, 180))],
)
def test_shared_correction_drives_every_variants_transforms(
    runtime: SimpleNamespace,
    variant_name: str,
    side: str,
    angle: float,
    expected: tuple[float, float, float],
) -> None:
    """Base Value rules give every variant identical physical placement transforms."""
    runtime.footprint.side, runtime.footprint.orientation_deg = side, angle
    base = part(value="Base device")
    corrections = (
        runtime.modules.data.Correction("^Base device$", 90, (1, 2)),
        runtime.modules.data.Correction("^Variant device$", 180, (5, 6)),
    )
    begin(
        runtime,
        default_parts=(base,),
        variant_name=variant_name,
        corrections=corrections,
    )
    runtime.footprint.value = "Changed after capture"
    (row,) = runtime.exporter.prepare_cpl(())
    value = "Base device" if not variant_name else "Variant device"
    assert tuple(float(item) for item in row[3:6]) == expected
    assert (row[0], row[1], row[2], row[6]) == (
        "R1",
        value,
        "Device",
        side,
    )
    runtime.exporter.generate_bom()
    assert _read_csv(runtime.exporter.get_staged_artifact_paths()["bom_csv"]) == [
        {
            "Comment": value,
            "Designator": "R1",
            "Footprint": "Device",
            "LCSC": "C999",
            "Quantity": "1",
        }
    ]
    runtime.parent.store.get_part.assert_not_called()
    runtime.parent.store.read_bom_parts.assert_not_called()
    runtime.exporter.abort_generation()


@pytest.mark.parametrize(
    "variant_name,variant_lcsc,expected",
    [
        ("", "C222", (10, -20, 90)),
        ("A", "C222", (12, -22, 180)),
        ("A", "C333", (7, -15, 45)),
        ("A", "", (7, -15, 45)),
        ("A", "C444", (9, -18, 0)),
    ],
)
def test_output_lcsc_correction_is_frozen_with_variant_bom_and_cpl(
    runtime: SimpleNamespace,
    variant_name: str,
    variant_lcsc: str,
    expected: tuple[float, float, float],
) -> None:
    """The ordered part drives placement; missing exact rules use Default Value."""
    corrections = (
        runtime.modules.data.LcscCorrection("C111", 90, (1, 2)),
        runtime.modules.data.LcscCorrection("C222", 180, (3, 4)),
        runtime.modules.data.LcscCorrection("C444", 0, (0, 0)),
        runtime.modules.data.Correction("^Base device$", 45, (-2, -3)),
        runtime.modules.data.Correction("^Variant device$", 270, (5, 6)),
    )
    source = snapshot(
        part(value="Variant device", lcsc=variant_lcsc),
        default_parts=(part(value="Base device", lcsc="C111"),),
        variants=("", "A"),
    )
    before_components = source.components
    before_rules = tuple(rule.db_row() for rule in corrections)
    runtime.exporter.begin_generation(
        source, variant_name, corrections, runtime.parent._read_board
    )
    runtime.footprint.value = "Changed after capture"
    runtime.exporter.generate_cpl()
    runtime.exporter.generate_bom()
    paths = runtime.exporter.get_staged_artifact_paths()
    (placement,) = _read_csv(paths["cpl_csv"])
    value = "Base device" if not variant_name else "Variant device"
    lcsc = "C111" if not variant_name else variant_lcsc
    assert (
        tuple(float(placement[field]) for field in ("Mid X", "Mid Y", "Rotation"))
        == expected
    )
    assert (placement["Designator"], placement["Val"], placement["Package"]) == (
        "R1",
        value,
        "Device",
    )
    assert _read_csv(paths["bom_csv"]) == [
        {
            "Comment": value,
            "Designator": "R1",
            "Footprint": "Device",
            "LCSC": lcsc,
            "Quantity": "1",
        }
    ]
    assert source.components == before_components
    assert tuple(rule.db_row() for rule in corrections) == before_rules
    runtime.parent.store.get_part.assert_not_called()
    runtime.parent.store.read_bom_parts.assert_not_called()
    runtime.exporter.abort_generation()


@pytest.mark.parametrize(
    "variant_name,lcsc,columns",
    [
        ("", "C111", ("Base Maker", "BASE-MPN")),
        ("A", "C222", ("Variant Maker", "VARIANT-MPN")),
    ],
)
def test_manufacturer_columns_follow_the_frozen_output_variant(
    runtime: SimpleNamespace,
    variant_name: str,
    lcsc: str,
    columns: tuple[str, str],
) -> None:
    """Default and named exports enrich their own frozen LCSC, not the active one."""
    catalog = {
        "C111": {"manufacturer": "Base Maker", "part_no": "BASE-MPN"},
        "C222": {"manufacturer": "Variant Maker", "part_no": "VARIANT-MPN"},
        "C999": {"manufacturer": "Active Maker", "part_no": "ACTIVE-MPN"},
    }
    looked_up: list[str] = []

    def catalog_details(code: str, *, strict: bool = False) -> dict[str, str]:
        """Answer from the stand-in catalog, recording each LCSC asked for."""
        assert strict, "catalog errors must reach the exporter"
        looked_up.append(code)
        return catalog.get(code, {})

    runtime.parent.settings = {"gerber": {"bom_manufacturer_columns": True}}
    runtime.parent.is_catalog_available = lambda: True
    runtime.parent._catalog_get_part_details = catalog_details
    # The active mapping the window would read still holds C999 for R1.
    runtime.parent.store.read_bom_parts.return_value = [
        {
            "value": "Active device",
            "refs": "R1",
            "footprint": "Package:Device",
            "lcsc": "C999",
        }
    ]
    begin(
        runtime,
        part(value="Variant device", lcsc="C222"),
        default_parts=(part(value="Base device", lcsc="C111"),),
        variants=("", "A"),
        variant_name=variant_name,
    )
    value = "Base device" if not variant_name else "Variant device"
    frozen = ((value, ("R1",), "Device", lcsc),)
    assert runtime.exporter.output_snapshot.bom_groups == frozen

    runtime.exporter.generate_bom()

    assert _read_csv(runtime.exporter.get_staged_artifact_paths()["bom_csv"]) == [
        {
            "Comment": value,
            "Designator": "R1",
            "Footprint": "Device",
            "LCSC": lcsc,
            "Quantity": "1",
            "Manufacturer": columns[0],
            "MPN": columns[1],
        }
    ]
    assert looked_up == [lcsc]
    # The snapshot keeps its groups; only the written file grows.
    assert runtime.exporter.output_snapshot.bom_groups == frozen
    runtime.parent.store.read_bom_parts.assert_not_called()
    runtime.exporter.abort_generation()


@pytest.mark.parametrize("invalid", [None, (), "wrong"])
def test_unresolved_corrections_never_create_variant_outputs(
    runtime: SimpleNamespace, invalid: Any
) -> None:
    """Only immutable validated correction records may enter a capture."""
    corrections = None if invalid is None else (invalid,)
    with pytest.raises(TypeError, match="Correction"):
        begin(runtime, corrections=corrections)
    assert runtime.exporter.output_snapshot is None
    assert not list(Path(runtime.exporter.outputdir).iterdir())


def test_a_part_moved_during_capture_is_in_no_output(runtime: SimpleNamespace) -> None:
    """The placements are compared as captured, not as the closing check reads them."""
    reads = 0

    def read() -> Any:
        """Move the origin once the rows have been taken from the first read."""
        nonlocal reads
        reads += 1
        if reads == 2:
            runtime.board.aux_origin_nm = (5, 5)
        return runtime.parent._read_board()

    begin(runtime, validate_source=read)
    exporter = runtime.exporter
    for output in (
        exporter.prepare_cpl,
        exporter.prepare_bom,
        exporter.publish_generation,
    ):
        with pytest.raises(RuntimeError, match="auxiliary origin changed"):
            output()


def test_base_change_during_capture_is_rejected_before_staging(
    runtime: SimpleNamespace,
) -> None:
    """The source validator still surrounds the entire shared-rule resolution."""
    calls = 0

    def validate() -> Any:
        """Represent a native Default Value changing during capture."""
        nonlocal calls
        calls += 1
        if calls > 1:
            raise RuntimeError("Default source changed")
        return runtime.parent._read_board()

    with pytest.raises(RuntimeError, match="Default source changed"):
        begin(runtime, validate_source=validate)
    assert calls == 2
    assert runtime.exporter.output_snapshot is None
    assert not list(Path(runtime.exporter.outputdir).iterdir())


@pytest.mark.parametrize(
    "flags,bom_count,cpl_count",
    [
        ({"pop": False}, 0, 0),
        ({"bom": False}, 0, 1),
        ({"pos": False}, 1, 0),
    ],
)
def test_variant_population_and_exclusions_are_independent(
    runtime: SimpleNamespace, flags: dict[str, bool], bom_count: int, cpl_count: int
) -> None:
    """Explicit variant flags replace live Default DNP and cached exclusions."""
    begin(runtime, part(**flags))
    assert len(runtime.exporter.prepare_cpl(())) == cpl_count
    runtime.exporter.generate_bom()
    assert (
        len(_read_csv(runtime.exporter.get_staged_artifact_paths()["bom_csv"]))
        == bom_count
    )
    runtime.exporter.abort_generation()


def _copies(
    runtime: SimpleNamespace, reference: str, *changes: dict[str, Any]
) -> tuple[assembly.ComponentVariantState, ...]:
    """Put footprints on the board that share a reference, and return their states."""
    keys = [f"{reference}-{index}" for index in range(len(changes))]
    footprints = [_placed(reference) for _ in keys]
    for footprint, key in zip(footprints, keys):
        footprint.uuid = key
    runtime.parent.board.footprints[:] = footprints
    return tuple(
        State(
            key,
            reference,
            "A",
            **{
                "value": "Variant device",
                "lcsc": "C999",
                "footprint": "Package:Device",
                **changed,
            },
        )
        for key, changed in zip(keys, changes)
    )


def test_a_variants_matching_copies_are_named_once_and_each_placed(
    runtime: SimpleNamespace,
) -> None:
    """A panel with design variants follows the rule every other panel does."""
    begin(runtime, *_copies(runtime, "R1", {}, {}))

    output = runtime.exporter.output_snapshot
    assert [group.references for group in output.bom_groups] == [("R1",)]
    assert [row[0] for row in output.cpl_rows] == ["R1", "R1"]
    runtime.exporter.abort_generation()


@pytest.mark.parametrize(
    "left_out",
    [{"bom": False, "pos": False}, {"pop": False}, {"is_artwork": True, "lcsc": ""}],
    ids=["excluded", "dnp", "artwork"],
)
def test_logos_sharing_a_reference_stop_no_variant(
    runtime: SimpleNamespace, left_out: dict[str, Any]
) -> None:
    """Issue #986: they reach neither file, so they need not match."""
    begin(
        runtime,
        *_copies(
            runtime,
            "REF**",
            {"footprint": "Lib:ESD-Logo", **left_out},
            {"footprint": "Lib:KiCad-Logo", **left_out},
        ),
    )

    output = runtime.exporter.output_snapshot
    assert (output.bom_groups, output.cpl_rows) == ((), ())
    runtime.exporter.abort_generation()


def test_a_variants_artwork_left_out_is_logged(
    runtime: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """The log names a logo that the variant's own flags put in the files."""
    drawing = {"footprint": "Lib:ESD-Logo", "is_artwork": True, "lcsc": ""}
    battery = {**drawing, "footprint": "Lib:Battery", "unread_number": "BAT-1"}
    with caplog.at_level("INFO"):
        begin(
            runtime,
            *_copies(
                runtime,
                "REF**",
                drawing,
                {**drawing, "bom": False, "pos": False},
                battery,
            ),
        )
    runtime.exporter.abort_generation()

    (warning,) = (
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING"
    )
    assert 'REF** (Battery, "BAT-1")' in warning

    assert (
        "Left out of the BOM and CPL, with no pads, LCSC number or MPN: REF** (ESD-Logo)"
        in caplog.messages
    )


def test_a_variants_heatsinks_sharing_a_reference_need_the_same_mpn(
    runtime: SimpleNamespace,
) -> None:
    """The other variants' MPNs don't matter to the one being written."""
    unnumbered = {"lcsc": "", "pad_count": 0}
    same = _copies(runtime, "HS1", *[{**unnumbered, "mpn": "HS-A"}] * 2)
    differ = _copies(
        runtime, "HS1", *({**unnumbered, "mpn": mpn} for mpn in ("HS-A", "HS-B"))
    )

    with pytest.raises(ValueError, match="which differ in MPN"):
        begin(runtime, *differ, default_parts=same)
    assert runtime.exporter.output_snapshot is None

    begin(runtime, *same, default_parts=differ)
    output = runtime.exporter.output_snapshot
    assert [group.references for group in output.bom_groups] == [("HS1",)]
    assert [row[0] for row in output.cpl_rows] == ["HS1", "HS1"]
    runtime.exporter.abort_generation()


def test_copies_trading_pad_centres_stop_a_variant_before_publication(
    runtime: SimpleNamespace,
) -> None:
    """Copies alike in the variant can still have different Default corrections."""
    exporter = runtime.exporter
    copies = _copies(runtime, "U1", {"value": "Common"}, {"value": "Common"})
    default = (replace(copies[0], value="Turned"), replace(copies[1], value="Plain"))
    fake = runtime.parent.fake
    turned, plain = runtime.board.footprints
    pads = [[fake.pad(position_nm=mm(x, 0))] for x in (2, 4)]
    turned.pads, plain.pads = pads
    corrections = (runtime.modules.data.Correction("^Turned$", 90, (0, 0)),)
    published = [Path(path) for path in exporter.get_artifact_paths().values()]

    begin(runtime, *copies, default_parts=default, corrections=corrections)
    assert sorted((row[3], row[5]) for row in exporter.output_snapshot.cpl_rows) == [
        ("1.000000", 90),
        ("3.000000", 0),
    ]
    stage_artifacts(exporter)
    turned.pads, plain.pads = reversed(pads)

    with pytest.raises(RuntimeError, match="placement.*changed"):
        exporter.publish_generation()
    exporter.abort_generation()
    assert not any(path.exists() for path in published)


def test_a_variants_mismatched_copies_are_listed_before_staging(
    runtime: SimpleNamespace,
) -> None:
    """The refusal gives the chosen variant's facts, as the matrix shows them."""
    default = _copies(runtime, "R1", {}, {})
    copies = _copies(runtime, "R1", {}, {"value": "22k", "side": "BOT", "x_mm": 1.5})

    with pytest.raises(ValueError) as refused:
        begin(runtime, *copies, default_parts=default)

    lines = str(refused.value).splitlines()
    assert "R1 is on 2 footprints, which differ in value:" in lines
    assert (
        "  - 22k, Package:Device, C999, in the BOM and CPL: bottom (1.50, 0.00)"
        in lines
    )
    assert runtime.exporter.output_snapshot is None
    assert not list(Path(runtime.exporter.outputdir).iterdir())

    begin(runtime, *copies, default_parts=default, variant_name="")
    assert len(runtime.exporter.output_snapshot.cpl_rows) == 2
    runtime.exporter.abort_generation()


@pytest.mark.parametrize("reference", ["", " "])
def test_a_part_without_a_reference_is_left_out_with_a_warning(
    runtime: SimpleNamespace, caplog: pytest.LogCaptureFixture, reference: str
) -> None:
    """A BOM line can't name it, so the log says which footprints they are."""
    begin(
        runtime,
        *_copies(
            runtime,
            reference,
            {"x_mm": 1.5},
            {"value": "Other", "side": "BOT"},
            {"pop": False},
            {"is_artwork": True, "lcsc": ""},
        ),
    )

    output = runtime.exporter.output_snapshot
    assert (output.bom_groups, output.cpl_rows) == ((), ())
    assert [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING"
    ] == [
        "Left out of the BOM and CPL, with no reference: "
        "Device, top (1.50, 0.00); Device, bottom (0.00, 0.00)"
    ]
    runtime.exporter.abort_generation()


@pytest.mark.parametrize("reference", ["*R1", "(J1)", "+5V", "?"])
def test_a_reference_that_starts_with_punctuation_is_in_both_variant_files(
    runtime: SimpleNamespace, reference: str
) -> None:
    """The matrix shows and prices the part, so the files can't drop it."""
    begin(runtime, *_copies(runtime, reference, {}))

    output = runtime.exporter.output_snapshot
    assert [group.references for group in output.bom_groups] == [(reference,)]
    assert [row[0] for row in output.cpl_rows] == [reference]
    runtime.exporter.abort_generation()


@pytest.mark.parametrize("variant_name", ["", "A"])
def test_a_reference_with_a_comma_is_refused_before_staging(
    runtime: SimpleNamespace, variant_name: str
) -> None:
    """One footprint named R90,R91 would read as two in the BOM's designators."""
    runtime.parent.board.footprints[:] = [_placed("R90,R91"), _placed("R90")]
    joined, absent = part("R90,R91"), part("R90", pop=False)
    with pytest.raises(ValueError, match="comma.*: 'R90,R91'\\."):
        begin(runtime, joined, absent, variant_name=variant_name)
    assert runtime.exporter.output_snapshot is None
    assert not list(Path(runtime.exporter.outputdir).iterdir())


@pytest.mark.parametrize(
    "changes,placed",
    [({"pop": False}, []), ({"bom": False}, ["R90,R91"]), ({"lcsc": ""}, [])],
    ids=["unpopulated", "excluded", "unassigned"],
)
def test_a_part_the_variant_leaves_out_of_the_bom_can_have_a_comma(
    runtime: SimpleNamespace, changes: dict[str, Any], placed: list[str]
) -> None:
    """Only a reference the variant's BOM would list has to be free of commas."""
    runtime.parent.board.footprints[:] = [_placed("R90,R91")]
    runtime.parent.settings = {"gerber": {"lcsc_bom_cpl": False}}
    begin(runtime, part("R90,R91", **changes))
    assert runtime.exporter.prepare_bom() == ()
    assert [row[0] for row in runtime.exporter.prepare_cpl(())] == placed
    runtime.exporter.abort_generation()


def test_empty_assignment_respects_output_policy(runtime: SimpleNamespace) -> None:
    """A cleared variant cannot recover C999 from cache or emit forbidden rows."""
    runtime.parent.settings = {"gerber": {"lcsc_bom_cpl": False}}
    begin(runtime, part(lcsc=""))
    runtime.parent.settings["gerber"]["lcsc_bom_cpl"] = True
    assert runtime.exporter.prepare_cpl(()) == ()
    runtime.exporter.generate_bom()
    assert _read_csv(runtime.exporter.get_staged_artifact_paths()["bom_csv"]) == []
    runtime.exporter.abort_generation()


@pytest.mark.parametrize("variant_name", ["", "A"])
def test_existing_anchored_package_correction_keeps_matching(
    runtime: SimpleNamespace, variant_name: str
) -> None:
    """Full native identity must not change legacy package-rule or output syntax."""
    runtime.footprint.library = "Package_TO_SOT_SMD"
    runtime.footprint.footprint = "SOT-23"
    correction = runtime.modules.data.Correction("^SOT-23$", 90, (0, 0))
    begin(
        runtime,
        part(footprint="Package_TO_SOT_SMD:SOT-23"),
        variant_name=variant_name,
        corrections=(correction,),
    )
    (row,) = runtime.exporter.prepare_cpl(())
    assert row[2] == "SOT-23"
    assert row[5] == 90
    assert runtime.exporter.output_snapshot.bom_groups[0].footprint == "SOT-23"
    runtime.exporter.abort_generation()


def test_boards_keep_independent_gerber_sources_and_archives(
    runtime: SimpleNamespace, tmp_path: Path
) -> None:
    """Generating another board in one project never imports or replaces its plots."""
    first = runtime.exporter
    display = SimpleNamespace(file_name=str(tmp_path / "display.kicad_pcb"))
    second = runtime.modules.fabrication.Fabrication(
        runtime.parent, SimpleNamespace(info=lambda: display)
    )
    assert first.gerberdir != second.gerberdir
    first_source = Path(first.gerberdir) / "copper.gbr"
    second_source = Path(second.gerberdir) / "copper.gbr"
    first_source.write_bytes(b"first copper")
    second_source.write_bytes(b"second copper")
    first_archive = first.zip_gerber_excellon()
    second_archive = second.zip_gerber_excellon()
    assert first_archive != second_archive
    with ZipFile(first_archive) as archive:
        assert archive.namelist() == ["copper.gbr"]
        assert archive.read("copper.gbr") == b"first copper"
    with ZipFile(second_archive) as archive:
        assert archive.namelist() == ["copper.gbr"]
        assert archive.read("copper.gbr") == b"second copper"
    previous = second_archive.read_bytes()
    first_source.write_bytes(b"updated first copper")
    first.zip_gerber_excellon()
    assert second_archive.read_bytes() == previous
    assert second_source.read_bytes() == b"second copper"


@pytest.mark.parametrize("variant_name", ["", "A"])
def test_impedance_reports_follow_variant_staging_and_disabled_regeneration(
    runtime: SimpleNamespace, tmp_path: Path, variant_name: str
) -> None:
    """Publish reports with the complete variant output and omit them when disabled."""
    exporter = runtime.exporter
    begin(runtime, variant_name=variant_name)
    public = {key: Path(path) for key, path in exporter.get_artifact_paths().items()}
    for path in public.values():
        path.write_bytes(b"previous")
    reports = []
    for extension in ("xlsx", "html"):
        source = tmp_path / f"report.{extension}"
        source.write_bytes(extension.encode())
        reports.append(
            runtime.modules.fabrication.ArchiveEntry(
                source, f"Required_impedance_control.{extension}"
            )
        )
    (Path(exporter.gerberdir) / "copper.gbr").write_bytes(b"variant copper")
    staged_zip = exporter.zip_gerber_excellon(reports)
    exporter.generate_bom()
    exporter.generate_cpl()
    assert staged_zip != public["gerber_zip"]
    assert {path.read_bytes() for path in public.values()} == {b"previous"}
    exporter.publish_generation()
    with ZipFile(public["gerber_zip"]) as archive:
        assert archive.namelist() == [
            "Required_impedance_control.html",
            "Required_impedance_control.xlsx",
            "copper.gbr",
        ]
        assert archive.read("Required_impedance_control.xlsx") == b"xlsx"
        assert archive.read("Required_impedance_control.html") == b"html"
    exporter.abort_generation()

    begin(runtime, variant_name=variant_name)
    (Path(exporter.gerberdir) / "copper.gbr").write_bytes(b"regenerated copper")
    exporter.zip_gerber_excellon()
    exporter.generate_bom()
    exporter.generate_cpl()
    exporter.publish_generation()
    with ZipFile(public["gerber_zip"]) as archive:
        assert archive.namelist() == ["copper.gbr"]
        assert archive.read("copper.gbr") == b"regenerated copper"
    exporter.abort_generation()


def test_unknown_variant_does_not_fall_back_to_default(
    runtime: SimpleNamespace,
) -> None:
    """Removal of a remembered output name stops before creating output."""
    with pytest.raises(ValueError, match="variant"):
        begin(runtime, variant_name="Removed")
    assert list(Path(runtime.exporter.outputdir).iterdir()) == []


@pytest.mark.parametrize(
    "change,error,message",
    [
        ("source", RuntimeError, "native source changed"),
        ("missing", FileNotFoundError, "missing"),
        ("geometry", RuntimeError, "placement or auxiliary origin changed"),
    ],
)
def test_invalid_generation_preserves_all_previous_outputs(
    runtime: SimpleNamespace, change: str, error: type[Exception], message: str
) -> None:
    """Incomplete output or changed native inputs cannot replace any previous artifact."""
    validate = MagicMock(side_effect=runtime.parent._read_board)
    begin(runtime, validate_source=validate)
    public = runtime.exporter.get_artifact_paths()
    for path in public.values():
        Path(path).write_bytes(b"previous")
    stage_artifacts(runtime.exporter)
    if change == "source":
        validate.side_effect = RuntimeError(message)
    elif change == "missing":
        Path(runtime.exporter.get_staged_artifact_paths()["bom_csv"]).unlink()
    else:
        runtime.footprint.position_nm = mm(99, 99)
    with pytest.raises(error, match=message):
        runtime.exporter.publish_generation()
    assert {Path(path).read_bytes() for path in public.values()} == {b"previous"}
    runtime.exporter.abort_generation()


def test_complete_generation_keeps_scratch_until_release(
    runtime: SimpleNamespace,
) -> None:
    """Published artifacts coexist with raw plots until their consumer releases them."""
    begin(runtime)
    public = runtime.exporter.get_artifact_paths()
    working = Path(runtime.exporter.gerberdir)
    stage_artifacts(runtime.exporter)
    with runtime.exporter.generation_publication():
        assert {Path(path).read_bytes() for path in public.values()} == {b"new"}
        assert working.exists()
    assert {Path(path).read_bytes() for path in public.values()} == {b"new"}
    assert working.exists()
    runtime.exporter.abort_generation()
    assert not working.exists()


@pytest.mark.parametrize("previous_cpl", [False, True])
def test_counter_commit_failure_restores_published_artifacts(
    runtime: SimpleNamespace, tmp_path: Path, previous_cpl: bool
) -> None:
    """An actual SQLite commit failure must restore old files and remove new ones."""
    begin(runtime)
    exporter = runtime.exporter
    public = {key: Path(value) for key, value in exporter.get_artifact_paths().items()}
    previous = {}
    for key, path in public.items():
        if key != "cpl_csv" or previous_cpl:
            previous[key] = ("previous " + key).encode()
            path.write_bytes(previous[key])
    stage_artifacts(exporter)
    database = tmp_path / "counter.db"
    with closing(sqlite3.connect(database)) as writer, writer:
        writer.execute("PRAGMA journal_mode = DELETE")
        writer.execute("CREATE TABLE metadata (generation_count INTEGER)")
        writer.execute("INSERT INTO metadata VALUES (7)")

    # A real reader permits BEGIN IMMEDIATE and UPDATE, but blocks COMMIT in
    # SQLite's rollback-journal mode. Keep the timeout short, not the behavior.
    with (
        closing(sqlite3.connect(database, timeout=0.01)) as writer,
        closing(sqlite3.connect(database)) as reader,
    ):
        reader.execute("BEGIN")
        assert reader.execute("SELECT * FROM metadata").fetchone() == (7,)
        with (
            pytest.raises(sqlite3.OperationalError, match="locked"),
            ExitStack() as publication,
            writer,
        ):
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE metadata SET generation_count = 8")
            publication.enter_context(exporter.generation_publication())
            assert {path.read_bytes() for path in public.values()} == {b"new"}
        reader.rollback()
        assert writer.execute("SELECT * FROM metadata").fetchone() == (7,)

    for key, path in public.items():
        assert (path.read_bytes() if path.exists() else None) == previous.get(key)
    assert not list(Path(exporter.outputdir).glob(".jlcpcb-recovery-*"))
    assert exporter.output_snapshot is not None
    exporter.abort_generation()


@pytest.mark.native_wx
@pytest.mark.parametrize("hook_exit", [0, 1], ids=["success", "failure"])
def test_post_hook_reads_published_variant_plots_before_generation_cleanup(
    window_ui: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hook_exit: int,
) -> None:
    """Real generation handlers keep current raw plots alive through a hook subprocess."""
    hook = tmp_path / "post_hook.py"
    hook.write_text(
        "import os\nfrom pathlib import Path\n"
        'gerbers = Path(os.environ["JLCPCB_GERBER_DIR"])\n'
        'project = Path(os.environ["JLCPCB_PROJECT_DIR"])\n'
        'assert all(Path(os.environ["JLCPCB_ARTIFACT_" + name]).is_file()\n'
        '           for name in ("GERBER_ZIP", "BOM_CSV", "CPL_CSV"))\n'
        '(project / "hook-dir.txt").write_text(str(gerbers), encoding="utf-8")\n'
        '(project / "hook-plots.txt").write_bytes(\n'
        '    (gerbers / "copper.gbr").read_bytes() + (gerbers / "drill.drl").read_bytes())\n'
        f"raise SystemExit({hook_exit})\n",
        encoding="utf-8",
    )
    run_process = subprocess.run

    def run_python_hook(
        command: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        """Use this environment's Python for a portable executable hook fixture."""
        return run_process([sys.executable, *command], **kwargs)

    monkeypatch.setattr(generate_hooks.subprocess, "run", run_python_hook)

    def check(ui: Any) -> None:
        dialog, board = ui.dialog, ui.board
        board.Drawings = lambda: ()
        board.parts[0].AddVariant("A").SetFieldValue("LCSC", "C999")
        ui.controller.refresh()
        exporter = dialog.fabrication
        original_gerbers = Path(exporter.gerberdir)
        (original_gerbers / "copper.gbr").write_bytes(b"previous copper")
        (original_gerbers / "drill.drl").write_bytes(b"previous drill")

        def write_plot(name: str, contents: bytes, *_args: Any) -> None:
            """Stand in only for unavailable native plotters, retaining actual files."""
            (Path(exporter.gerberdir) / name).write_bytes(contents)

        exporter.generate_geber = partial(write_plot, "copper.gbr", b"variant copper\n")
        exporter.generate_excellon = partial(
            write_plot, "drill.drl", b"variant drill\n"
        )
        exporter.fill_zone_regions = lambda: []
        dialog.settings["hooks"] = {"post_script": str(hook)}
        dialog.settings["gerber"]["force_drc"] = False
        dialog.settings["general"]["order_number"] = False

        dialog.generate_fabrication_data()

        assert (tmp_path / "hook-plots.txt").read_bytes() == (
            b"variant copper\nvariant drill\n"
        )
        working = Path((tmp_path / "hook-dir.txt").read_text(encoding="utf-8"))
        assert working != original_gerbers
        assert not working.parent.exists()
        assert Path(exporter.gerberdir) == original_gerbers
        assert (original_gerbers / "copper.gbr").read_bytes() == b"previous copper"
        assert exporter.output_snapshot is None
        assert not ui.controller.session.generating
        assert dialog.generate_button.IsEnabled()
        assert ui.controller.view._mutations_enabled
        assert ui.cache.get_generation_count() == 1
        public = exporter.get_artifact_paths()
        with ZipFile(public["gerber_zip"]) as archive:
            assert archive.read("copper.gbr") == b"variant copper\n"
            assert archive.read("drill.drl") == b"variant drill\n"
        assert _read_csv(public["bom_csv"])[0]["LCSC"] == "C999"
        assert _read_csv(public["cpl_csv"])[0]["Designator"] == "R1"
        assert len(ui.messages) == hook_exit
        if hook_exit:
            assert "post-generate hook failed" in ui.messages[0].lower()

    window_ui.run(check)


@pytest.mark.parametrize("publish", [False, True], ids=["abort", "publish"])
def test_staging_cleanup_failure_releases_generation_for_retry(
    runtime: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    publish: bool,
) -> None:
    """Cleanup failure neither traps the session nor invalidates published outputs."""
    exporter = runtime.exporter
    original_gerbers = exporter.gerberdir
    begin(runtime)
    working = Path(next(iter(exporter.get_staged_artifact_paths().values()))).parent
    destinations = tuple(Path(path) for path in exporter.get_artifact_paths().values())
    for path in destinations:
        path.write_bytes(b"previous")
    stage_artifacts(exporter)
    original_cleanup = TemporaryDirectory.cleanup

    def fail_staging_cleanup(directory: TemporaryDirectory) -> None:
        if Path(directory.name) == working:
            raise OSError("staging cleanup denied")
        original_cleanup(directory)

    with monkeypatch.context() as patch:
        patch.setattr(TemporaryDirectory, "cleanup", fail_staging_cleanup)
        if publish:
            exporter.publish_generation()
        exporter.abort_generation()
    assert exporter.output_snapshot is None
    assert str(working) in caplog.text
    assert exporter.gerberdir == original_gerbers
    assert exporter.get_staged_artifact_paths() == exporter.get_artifact_paths()
    assert {path.read_bytes() for path in destinations} == {
        b"new" if publish else b"previous"
    }
    begin(runtime)
    stage_artifacts(exporter, b"retry")
    exporter.publish_generation()
    assert {path.read_bytes() for path in destinations} == {b"retry"}
    exporter.abort_generation()


@pytest.mark.parametrize(
    "stem,variant,label",
    [
        ("board", "", ""),
        ("board", "Default", "Default"),
        ("board", "Production-" + "x" * 40, "Production-" + "x" * 40),
        ("board", 'Build<>:"/\\|?*\x00\t\nTest', "Build-Test"),
        ("board", "試作", "試作"),
        ("board", "e\u0301", "é"),
        ("電路" * 35, "A", "A"),
        ("b" * 220, "試作", "試作"),
        ("b" * 230, "ABCD", "ABCD"),
    ],
)
def test_artifact_names_keep_complete_readable_board_and_variant_names(
    runtime: SimpleNamespace, stem: str, variant: str, label: str
) -> None:
    """Filename formatting needs no plotting or publication for each text input."""
    runtime.exporter.filename = f"{stem}.kicad_pcb"
    for prefix, extension in (("BOM", "csv"), ("CPL", "csv"), ("GERBER", "zip")):
        suffix = f"--variant-{label}" if variant else ""
        name = runtime.exporter._artifact_name(prefix, extension, variant)
        assert name == f"{prefix}-{stem}{suffix}.{extension}"
        assert len(name.encode("utf-8")) <= 255
    if len(stem) == 230:
        assert len(name.encode("utf-8")) == 255


@pytest.mark.parametrize(
    "variants,selected,stem,error",
    [
        (("A/B", "A:B"), "A/B", "board", "collid"),
        (("A", "a"), "A", "board", "collid"),
        (("é", "e\u0301"), "é", "board", "collid"),
        (("ΐ", "Ϊ\u0301"), "ΐ", "board", "collid"),
        (("/",), "/", "board", "empty"),
        (("試" * 80,), "試" * 80, "board", "255"),
        (("ABCDE",), "ABCDE", "b" * 230, "255"),
    ],
    ids=[
        "unsafe",
        "case",
        "unicode",
        "casefold-normalization",
        "empty",
        "utf8",
        "gerber",
    ],
)
def test_invalid_artifact_names_are_rejected_before_staging(
    runtime: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    variants: tuple[str, ...],
    selected: str,
    stem: str,
    error: str,
) -> None:
    """All invalid name classes fail before allocating output resources."""
    runtime.exporter.filename = f"{stem}.kicad_pcb"
    directory = MagicMock()
    monkeypatch.setattr(runtime.modules.fabrication, "TemporaryDirectory", directory)
    with pytest.raises(ValueError, match=error) as failure:
        begin(runtime, variants=("", *variants), variant_name=selected)
    directory.assert_not_called()
    assert runtime.exporter.output_snapshot is None
    assert not list(Path(runtime.exporter.outputdir).iterdir())
    if error == "collid":
        assert all(repr(name) in str(failure.value) for name in variants)


def test_rejected_name_preserves_published_outputs_and_allows_another_variant(
    runtime: SimpleNamespace,
) -> None:
    """Default and unrelated named outputs remain usable despite catalog conflicts."""
    exporter = runtime.exporter
    variants = ("", "A", "a", "A/B", "A:B", "/", "試" * 80, "B")
    previous: dict[Path, bytes] = {}
    for selected in ("", "B"):
        begin(runtime, variants=variants, variant_name=selected)
        marker = selected.encode() or b"Default"
        stage_artifacts(exporter, marker)
        exporter.publish_generation()
        exporter.abort_generation()
        paths = exporter.get_artifact_paths()
        suffix = f"--variant-{selected}" if selected else ""
        assert {Path(path).name for path in paths.values()} == {
            f"{prefix}-board{suffix}.{ext}"
            for prefix, ext in (("BOM", "csv"), ("CPL", "csv"), ("GERBER", "zip"))
        }
        previous.update((Path(path), marker) for path in paths.values())
        assert len(previous) == (3 if selected == "" else 6)
        gerberdir = exporter.gerberdir
        with pytest.raises(ValueError, match="collid"):
            begin(runtime, variants=variants, variant_name="A")
        assert exporter.output_snapshot is None and exporter.variant_name == selected
        assert (
            exporter.gerberdir == gerberdir and exporter.get_artifact_paths() == paths
        )
        assert {
            path: path.read_bytes() for path in Path(exporter.outputdir).iterdir()
        } == previous


@pytest.mark.parametrize(
    "method", ["generate_bom", "generate_cpl", "generate_geber", "zip_gerber_excellon"]
)
def test_expired_named_context_never_falls_back_to_base(
    runtime: SimpleNamespace, method: str
) -> None:
    """A finished/aborted named operation cannot write Default data to its paths."""
    begin(runtime)
    runtime.exporter.abort_generation()
    with pytest.raises(RuntimeError, match="requires a new generation snapshot"):
        getattr(runtime.exporter, method)()


def _view(**changes: bool) -> MagicMock:
    """Stand for the backend's view of a board that has, or has not, changed since."""
    view = MagicMock(
        spec=[
            "board",
            "board_changed",
            "close",
            "export_drill",
            "text_variables_changed",
        ]
    )
    view.board_changed.return_value = changes.get("board", False)
    view.text_variables_changed.return_value = changes.get("text_variables", False)
    return view


def test_plots_and_reports_share_one_view_of_the_output_variant(
    runtime: SimpleNamespace,
) -> None:
    """The view is made for the first plot, and closed when the generation ends."""
    exporter = runtime.exporter
    board_view = MagicMock(return_value=_view())
    begin(runtime, board_view=board_view)
    board_view.assert_not_called()

    exporter.generate_excellon()

    view = board_view.return_value
    view.export_drill.assert_called_once_with(exporter.gerberdir)
    assert exporter.get_report_board() is view.board
    board_view.assert_called_once_with("A")
    view.close.assert_not_called()
    staging = Path(exporter._generation.directory.name)
    board_view.return_value.close.side_effect = RuntimeError("KiCad failed")
    with pytest.raises(RuntimeError, match="KiCad failed"):
        exporter.abort_generation()
    board_view.return_value.close.assert_called_once_with()
    assert exporter._generation is None
    assert not staging.exists()


def test_without_an_output_variant_the_open_board_is_plotted(
    runtime: SimpleNamespace,
) -> None:
    """An ordinary board is plotted itself, and has no variant to report on."""
    exporter = runtime.exporter
    exporter.backend.export_drill = MagicMock()

    exporter.generate_excellon()

    exporter.backend.export_drill.assert_called_once_with(exporter.gerberdir)
    with pytest.raises(RuntimeError, match="No staged fabrication generation"):
        exporter.get_report_board()


def test_a_board_that_changed_while_it_was_copied_is_not_plotted(
    runtime: SimpleNamespace,
) -> None:
    """The view is closed at once, not when the failure's traceback lets go of it."""
    view = _view()

    def board_view(_variant: str) -> MagicMock:
        validate.side_effect = RuntimeError("source changed while it was copied")
        return view

    validate = MagicMock(side_effect=runtime.parent._read_board)
    begin(runtime, validate_source=validate, board_view=board_view)
    with pytest.raises(RuntimeError, match="source changed"):
        runtime.exporter.generate_excellon()
    view.export_drill.assert_not_called()
    view.close.assert_called_once_with()
    assert runtime.exporter._generation.view is None
    runtime.exporter.abort_generation()


def test_a_board_that_changed_since_its_last_plot_is_not_plotted_again(
    runtime: SimpleNamespace,
) -> None:
    """Each plot checks the board first, though the view was made before."""
    view = _view()
    validate = MagicMock(side_effect=runtime.parent._read_board)
    begin(runtime, validate_source=validate, board_view=lambda _variant: view)
    runtime.exporter.generate_excellon()

    validate.side_effect = RuntimeError("source changed since")

    with pytest.raises(RuntimeError, match="source changed since"):
        runtime.exporter.generate_excellon()
    view.export_drill.assert_called_once_with(runtime.exporter.gerberdir)
    runtime.exporter.abort_generation()


@pytest.mark.parametrize(
    "change,error",
    [
        ("board", "manufacturing data changed after plotting"),
        ("text_variables", "Project text variables changed"),
    ],
)
def test_changed_plot_source_preserves_previous_artifacts(
    runtime: SimpleNamespace, change: str, error: str
) -> None:
    """Publication asks the plotted view about the board and the project's text."""
    begin(runtime, board_view=lambda _variant: _view(**{change: True}))
    runtime.exporter.generate_excellon()
    public = runtime.exporter.get_artifact_paths()
    for path in public.values():
        Path(path).write_bytes(b"previous")
    stage_artifacts(runtime.exporter)
    with pytest.raises(RuntimeError, match=error):
        runtime.exporter.publish_generation()
    assert {Path(path).read_bytes() for path in public.values()} == {b"previous"}
    runtime.exporter.abort_generation()


def test_split_designator_rows_are_not_value_conflicts(
    runtime: SimpleNamespace,
) -> None:
    """A large identical group split across lines must not look like a value conflict."""
    references = [f"R{index:05d}" for index in range(400)]
    runtime.board.footprints = [_placed(ref) for ref in references]
    begin(runtime, *(part(ref) for ref in references))
    assert len(runtime.exporter.output_snapshot.bom_groups) == 1
    runtime.exporter.generate_bom()
    written = _read_csv(runtime.exporter.get_staged_artifact_paths()["bom_csv"])
    assert len(written) > 1
    designators = [ref for row in written for ref in row["Designator"].split(",")]
    assert designators == references
    assert runtime.exporter.get_part_consistency_warnings() == {}
    runtime.exporter.abort_generation()


@pytest.mark.parametrize(
    "rollback_fails", [False, True], ids=["restored", "recovery-retained"]
)
@pytest.mark.parametrize("previous_bom", [False, True], ids=["new-bom", "prior-bom"])
def test_partial_publication_restores_outputs_or_retains_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rollback_fails: bool,
    previous_bom: bool,
) -> None:
    """Second-file failure either restores prior outputs or identifies recovery copies."""
    pairs = []
    for name in ("BOM", "CPL", "GERBER"):
        source, destination = tmp_path / f"new-{name}", tmp_path / name
        source.write_bytes(b"new")
        if previous_bom or name != "BOM":
            destination.write_bytes(b"previous")
        pairs.append((source, destination))
    original = fabrication_archive.os.replace

    def fail_second(source: Any, destination: Any) -> None:
        if Path(source).name == "new-CPL" or (
            rollback_fails and Path(source).name == "0"
        ):
            raise OSError("publication denied")
        original(source, destination)

    monkeypatch.setattr(fabrication_archive.os, "replace", fail_second)
    if rollback_fails and not previous_bom:
        monkeypatch.setattr(
            Path, "unlink", MagicMock(side_effect=OSError("compensation denied"))
        )
    error = RuntimeError if rollback_fails else OSError
    with pytest.raises(
        error, match="Recovery copies:" if rollback_fails else "publication denied"
    ) as failure:
        fabrication_archive.publish_artifact_set(tuple(pairs))
    if rollback_fails:
        assert str(tmp_path / "BOM") in str(failure.value)
        (recovery,) = tmp_path.glob(".jlcpcb-recovery-*")
        if previous_bom:
            assert (recovery / "0").read_bytes() == b"previous"
        else:
            assert (tmp_path / "BOM").read_bytes() == b"new"
            assert not (recovery / "0").exists()
            assert (recovery / "1").read_bytes() == b"previous"
    else:
        assert (tmp_path / "BOM").exists() is previous_bom
        if previous_bom:
            assert (tmp_path / "BOM").read_bytes() == b"previous"
        assert not list(tmp_path.glob(".jlcpcb-recovery-*"))
    assert [destination.read_bytes() for _, destination in pairs[1:]] == [
        b"previous"
    ] * 2


@pytest.mark.parametrize("failure", ["none", "publication", "bookkeeping"])
def test_recovery_cleanup_preserves_publication_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    """Recovery-file cleanup does not hide either success or the original failure."""
    source = tmp_path / "new-BOM"
    source.write_bytes(b"new")
    destination = tmp_path / "BOM"
    destination.write_bytes(b"previous")

    def fail_cleanup(path: Path) -> None:
        raise OSError("recovery cleanup denied")

    def fail_replace(source: Any, destination: Any) -> None:
        raise OSError("publication denied")

    monkeypatch.setattr(fabrication_archive.shutil, "rmtree", fail_cleanup)
    if failure == "publication":
        monkeypatch.setattr(fabrication_archive.os, "replace", fail_replace)
        with pytest.raises(OSError, match="publication denied"):
            fabrication_archive.publish_artifact_set(((source, destination),))
    elif failure == "bookkeeping":
        with (
            pytest.raises(sqlite3.OperationalError, match="commit failed"),
            fabrication_archive.artifact_publication(((source, destination),)),
        ):
            raise sqlite3.OperationalError("commit failed")
    else:
        fabrication_archive.publish_artifact_set(((source, destination),))
    assert destination.read_bytes() == (b"new" if failure == "none" else b"previous")
    (recovery,) = tmp_path.glob(".jlcpcb-recovery-*")
    if failure != "bookkeeping":
        assert (recovery / "0").read_bytes() == b"previous"
    assert str(recovery) in caplog.text


def _plot(
    pcbnew: ModuleType,
    board: Any,
    directory: Path,
    suffix: str,
    file_format: Any,
    *,
    crossout: bool = True,
) -> str:
    """Render one actual fabrication layer for text and geometry assertions."""
    controller = pcbnew.PLOT_CONTROLLER(board)
    options = controller.GetPlotOptions()
    options.SetOutputDirectory(str(directory))
    options.SetPlotFrameRef(False)
    options.SetPlotValue(True)
    options.SetPlotReference(True)
    options.SetCrossoutDNPFPsOnFabLayers(crossout)
    options.SetSketchDNPFPsOnFabLayers(False)
    options.SetHideDNPFPsOnFabLayers(False)
    controller.SetLayer(pcbnew.F_Fab)
    try:
        assert controller.OpenPlotfile(suffix, file_format)
        assert controller.PlotLayer()
        path = Path(controller.GetPlotFileName())
    finally:
        controller.ClosePlot()
    return path.read_text(encoding="utf-8")


def _svg_content(text: str) -> str:
    """Ignore only the output filename and timestamp in the SVG document title."""
    return re.sub(r"<title>.*?</title>", "", text)


def _gerber_content(text: str) -> str:
    """Normalize creation times while preserving project metadata and geometry."""
    # KiCad emits the current time in GERBER_PLOTTER::StartPlot and in
    # GbrMakeCreationDateAttributeString, so identical plots can cross a second.
    text = re.sub(
        r"(?m)^(G04 Created by KiCad \([^\n]*\) date )[^\n*]+(\*)$",
        r"\1<TIMESTAMP>\2",
        text,
    )
    return re.sub(
        r"(?m)^((?:%|G04 #@! )TF\.CreationDate,)[^*\n]*(\*%?)$",
        r"\1<TIMESTAMP>\2",
        text,
    )


@pytest.mark.native_kicad
@pytest.mark.kicad_variants
@requires_native_plotting
def test_native_variant_text_project_variables_and_dnp_marks(
    native_runtime: SimpleNamespace, tmp_path: Path
) -> None:
    """A DNP assembly substitutes its fields and gains marks absent from Default."""
    plot = partial(_plot, native_runtime.pcbnew, native_runtime.board, tmp_path)
    svg = native_runtime.pcbnew.PLOT_FORMAT_SVG
    default = plot("default", svg)
    assert _svg_content(default) == _svg_content(
        plot("default-no-cross", svg, crossout=False)
    )
    assert ">BASEVALUE</text>" in default and ">C123</text>" in default
    native_runtime.board.SetCurrentVariant("A")
    variant = plot("variant", svg)
    assert _svg_content(variant) != _svg_content(
        plot("variant-no-cross", svg, crossout=False)
    )
    assert ">VARIANTVALUE</text>" in variant and ">C999</text>" in variant
    assert ">A; DNP assembly; PROJECT-TOKEN</text>" in variant


@pytest.mark.native_kicad
@pytest.mark.kicad_variants
@requires_native_plotting
def test_native_serialization_and_production_plot_clone_preserve_rendering(
    native_runtime: SimpleNamespace, tmp_path: Path
) -> None:
    """Real save/load preserves plots while production isolation keeps B selected."""
    pcbnew, board = native_runtime.pcbnew, native_runtime.board
    board.SetCurrentVariant("A")
    svg = _plot(pcbnew, board, tmp_path, "direct", pcbnew.PLOT_FORMAT_SVG)
    gerber = _plot(pcbnew, board, tmp_path, "direct", pcbnew.PLOT_FORMAT_GERBER)
    board.SetCurrentVariant("B")
    source_path = tmp_path / "serialized.kicad_pcb"
    io = pcbnew.PCB_IO_MGR
    io.Save(io.KICAD_SEXP, str(source_path), board)
    first_serialization = source_path.read_bytes()
    io.Save(io.KICAD_SEXP, str(source_path), board)
    assert source_path.read_bytes() == first_serialization
    session = native_runtime.session
    session.set_output_variant("A")
    snapshot, name = session.begin_generation()
    exporter = native_runtime.fabrication.Fabrication(
        SimpleNamespace(settings={}), session.board_session.backend
    )
    try:
        exporter.begin_generation(
            snapshot,
            name,
            (),
            session.validate_generation,
        )
        clone = exporter.get_report_board()
        assert str(clone.GetCurrentVariant()) == "A"
        assert str(board.GetCurrentVariant()) == "B"
        assert _svg_content(
            _plot(pcbnew, clone, tmp_path, "clone", pcbnew.PLOT_FORMAT_SVG)
        ) == _svg_content(svg)
        assert _gerber_content(
            _plot(pcbnew, clone, tmp_path, "clone", pcbnew.PLOT_FORMAT_GERBER)
        ) == _gerber_content(gerber)
        session.validate_generation()
        io.Save(io.KICAD_SEXP, str(source_path), board)
        assert source_path.read_bytes() == first_serialization
    finally:
        exporter.abort_generation()
        session.end_generation()


def _read_csv(path: str) -> list[dict[str, str]]:
    """Read the public artifact independently from the exporter's in-memory rows."""
    with Path(path).open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


@pytest.mark.native_kicad
@pytest.mark.kicad_variants
@requires_native_plotting
def test_native_exports_publish_each_variant_with_shared_physical_corrections(
    native_runtime: SimpleNamespace,
) -> None:
    """Native snapshots publish nine coexisting files without selecting output variants."""
    board = native_runtime.board
    board.SetCurrentVariant("A")
    session = native_runtime.session
    exporter = native_runtime.fabrication.Fabrication(
        SimpleNamespace(settings={}), session.board_session.backend
    )
    corrections = (
        native_runtime.correction_data.Correction("^BASEVALUE$", 180, (0.5, -0.25)),
        native_runtime.correction_data.Correction("^ROTATED$", 90, (0, 0)),
    )
    artifacts: dict[str, bytes] = {}
    placements = []
    try:
        for name in ("", "A", "B"):
            session.set_output_variant(name)
            snapshot, output_name = session.begin_generation()
            exporter.begin_generation(
                snapshot,
                output_name,
                corrections,
                session.validate_generation,
            )
            exporter.generate_geber(2)
            exporter.generate_excellon()
            exporter.zip_gerber_excellon()
            exporter.generate_cpl()
            exporter.generate_bom()
            paths = exporter.get_artifact_paths()
            exporter.publish_generation()
            bom, cpl = _read_csv(paths["bom_csv"]), _read_csv(paths["cpl_csv"])
            assert len(bom) == len(cpl) == (0 if name == "A" else 1)
            if cpl:
                expected = ("ROTATED", "C777") if name == "B" else ("BASEVALUE", "C123")
                assert (bom[0]["Comment"], bom[0]["LCSC"]) == expected
                assert cpl[0]["Package"] == "SOT-23"
                placement = tuple(
                    float(cpl[0][field]) for field in ("Mid X", "Mid Y", "Rotation")
                )
                assert placement == (30.5, -29.75, 180.0)
                placements.append(placement)
            with ZipFile(paths["gerber_zip"]) as archive:
                assert archive.testzip() is None
                assert any("JLC_FAB" in name for name in archive.namelist())
            assert str(board.GetCurrentVariant()) == "A"
            session.validate_generation()
            exporter.abort_generation()
            session.end_generation()
            assert not set(paths.values()).intersection(artifacts)
            assert all(
                Path(path).read_bytes() == data for path, data in artifacts.items()
            )
            artifacts.update((path, Path(path).read_bytes()) for path in paths.values())
        assert len(artifacts) == 9
        assert len(placements) == 2 and placements[0] == placements[1]
        assert all(artifacts.values())
        assert not list(Path(exporter.outputdir).glob(".jlcpcb-generation-*"))
    finally:
        exporter.abort_generation()
        session.end_generation()

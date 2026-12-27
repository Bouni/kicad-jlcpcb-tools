"""Protect real CPL output from invalid storage and stale correction snapshots."""

from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from tests.correction_test_support import fresh_library, raw_rows, seed_raw
from tests.fabrication_test_support import (
    library as correction_library,
    make_fabrication,
    make_footprint,
    mm,
    modules as fabrication_modules,
    read_cpl,
)

modules = fabrication_modules
library = correction_library


def _watch_matching(
    modules: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> MagicMock:
    """Record each search for the rule that applies to a footprint."""
    matcher = MagicMock(wraps=modules.fabrication.match_correction)
    monkeypatch.setattr(modules.fabrication, "match_correction", matcher)
    return matcher


def _matched(matcher: MagicMock) -> list[str]:
    """Return the references a rule was looked up for, in order."""
    return [call.args[1] for call in matcher.call_args_list]


@pytest.mark.parametrize(
    ("records", "expected"),
    [
        (
            (("Device", 90, (1, 2)),),
            ((10, -20, 90), (27, -37, 180)),
        ),
        (
            (("Device", 90, (1, 2)), ("U", 0, (0, 0))),
            ((9, -18, 0), (29, -38, 90)),
        ),
        (
            (("unused", 90, (1, 2)),),
            ((9, -18, 0), (29, -38, 90)),
        ),
    ],
)
def test_cpl_resolves_each_footprint_once_for_both_transforms(
    modules: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    records: tuple[tuple[str, int, tuple[int, int]], ...],
    expected: tuple[tuple[int, int, int], ...],
) -> None:
    """One selected rule, including zero and no match, drives both placement fields."""
    fabrication = make_fabrication(modules, SimpleNamespace(), tmp_path)
    matcher = _watch_matching(modules, monkeypatch)

    fabrication.generate_cpl(tuple(modules.data.Correction(*row) for row in records))

    assert [
        tuple(float(row[field]) for field in ("Mid X", "Mid Y", "Rotation"))
        for row in read_cpl(fabrication)
    ] == list(expected)
    assert _matched(matcher) == ["U1", "U2"]


def test_cpl_skipped_footprints_do_not_resolve_corrections(
    modules: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DNP, missing parts, position exclusions and the LCSC filter skip matching."""
    fabrication = make_fabrication(modules, SimpleNamespace(), tmp_path)
    footprints = [make_footprint(f"U{index}") for index in range(1, 7)]
    footprints[1].dnp = True
    footprints[2].reference = ""  # the parts list has no row for it
    footprints[3].attributes = 4  # excluded from the placement file
    footprints[4].lcsc = ""
    fabrication.parent.board.footprints = footprints
    fabrication.parent.settings = {"gerber": {"lcsc_bom_cpl": False}}
    matcher = _watch_matching(modules, monkeypatch)

    fabrication.generate_cpl(())

    assert [row["Designator"] for row in read_cpl(fabrication)] == ["U1", "U6"]
    assert _matched(matcher) == ["U1", "U6"]


def test_cpl_resolves_new_rules_on_each_export(
    modules: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reusing the exporter cannot retain a previous match or previous no-match."""
    fabrication = make_fabrication(modules, SimpleNamespace(), tmp_path)
    matcher = _watch_matching(modules, monkeypatch)
    snapshots = (
        (),
        (modules.data.Correction("Device", 90, (1, 2)),),
        (modules.data.Correction("Device", 180, (-1, -2)),),
        (),
    )
    expected = (
        (9, -18, 0),
        (10, -20, 90),
        (8, -16, 180),
        (9, -18, 0),
    )

    for corrections, placement in zip(snapshots, expected):
        matcher.reset_mock()
        fabrication.generate_cpl(corrections)
        row = read_cpl(fabrication)[0]
        assert (
            tuple(float(row[field]) for field in ("Mid X", "Mid Y", "Rotation"))
            == placement
        )
        assert matcher.call_count == 2


@pytest.mark.parametrize("existing_output", [False, True])
@pytest.mark.parametrize(
    "offset,x,origin,side,angle",
    [
        ((sys.float_info.max, 0), 0, 0, "top", 0),
        ((1e12, 0), 0, 0, "top", 0),
        ((1e-6, 0), 2**31 - 1, 0, "top", 0),
        ((-1e-6, 0), -(2**31), 0, "top", 0),
        ((0, 0), 2**31 - 1, -1, "top", 0),
        ((-1e-6, 0), 2**31 - 1, 0, "bottom", 180),
        ((2000, 2000), 0, 0, "top", 45),
    ],
)
def test_coordinate_overflow_preserves_complete_cpl(
    modules: SimpleNamespace,
    library: Any,
    tmp_path: Path,
    existing_output: bool,
    offset: tuple[float, float],
    x: int,
    origin: int,
    side: str,
    angle: int,
) -> None:
    """A late placement error cannot truncate old output or create a partial file."""
    library.save_correction_data("U2", 0, offset)
    fabrication = make_fabrication(modules, library, tmp_path)
    board = fabrication.parent.board
    board.footprints[1] = make_footprint("U2", side, angle, (x, 0))
    board.aux_origin_nm = (origin, 0)
    destination = Path(fabrication.get_cpl_csv_path())
    if existing_output:
        destination.write_bytes(b"previous complete CPL")

    with pytest.raises(ValueError, match="U2.*correction 'U2'"):
        fabrication.generate_cpl()

    assert (destination.read_bytes() if destination.exists() else None) == (
        b"previous complete CPL" if existing_output else None
    )


@pytest.mark.parametrize("coordinate", [-(2**31), 2**31 - 1])
@pytest.mark.parametrize("origin", [0, 100])
def test_cpl_accepts_coordinate_boundary_and_unused_large_offset(
    modules: SimpleNamespace,
    library: Any,
    tmp_path: Path,
    coordinate: int,
    origin: int,
) -> None:
    """Only final placements must fit, including after an origin-canceling offset."""
    library.save_correction_data("unmatched", 0, (sys.float_info.max, 0))
    library.save_correction_data("U1", 0, (origin / 1e6, -origin / 1e6))
    fabrication = make_fabrication(modules, library, tmp_path)
    board = fabrication.parent.board
    board.aux_origin_nm = (origin, -origin)
    board.footprints = [make_footprint("U1", "top", 0, (coordinate, coordinate))]

    fabrication.generate_cpl()

    row = read_cpl(fabrication)[0]
    assert row["Mid X"] == f"{coordinate / 1e6:.6f}"
    assert row["Mid Y"] == f"{-coordinate / 1e6:.6f}"


@pytest.mark.parametrize(
    "row,field",
    [
        (("unused", "47u", 0, 0), "rotation"),
        (("unused", None, 0, 0), "rotation"),
        (("unused", 90.5, 0, 0), "rotation"),
        (("unused", 90, "invalid", 0), "offset_x"),
        (("unused", 90, 0, "invalid"), "offset_y"),
        (("unused", 90, float("inf"), 0), "offset_x"),
        (("unused", 90, 0, None), "offset_y"),
        (("[", 90, 0, 0), "pattern"),
        ((None, 90, 0, 0), "pattern"),
        ((b"unused", 90, 0, 0), "pattern"),
    ],
)
@pytest.mark.parametrize("existing_output", [False, True])
def test_invalid_storage_preserves_output_before_board_work(
    modules: SimpleNamespace,
    library: Any,
    tmp_path: Path,
    row: tuple[object, ...],
    field: str,
    existing_output: bool,
) -> None:
    """Even unmatched invalid rows block output without truncation or stale reuse."""
    seed_raw(library, [("Device", 90, 1, 2), row])
    before = raw_rows(library)
    fabrication = make_fabrication(modules, fresh_library(library), tmp_path)
    destination = Path(fabrication.get_cpl_csv_path())
    if existing_output:
        destination.write_bytes(b"previous CPL\r\nuntouched\x00")

    with pytest.raises(ValueError) as error:
        fabrication.generate_cpl()

    assert "Open Corrections Manager" in str(error.value)
    assert field not in str(error.value)
    assert library.correctionsdb_file in str(error.value)
    assert raw_rows(library) == before
    assert fabrication.parent.reads == 0
    if existing_output:
        assert destination.read_bytes() == b"previous CPL\r\nuntouched\x00"
    else:
        assert not destination.exists()


@pytest.mark.parametrize("failure", ["missing", "directory", "corrupt", "schema"])
def test_storage_failure_preserves_existing_cpl(
    modules: SimpleNamespace, library: Any, tmp_path: Path, failure: str
) -> None:
    """Unreadable correction storage never becomes an implicit empty correction set."""
    database = Path(library.correctionsdb_file)
    if failure == "schema":
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("DROP TABLE correction")
    else:
        database.unlink()
        if failure == "directory":
            database.mkdir()
        elif failure == "corrupt":
            database.write_bytes(b"this is not a SQLite database")
    fabrication = make_fabrication(modules, fresh_library(library), tmp_path)
    destination = Path(fabrication.get_cpl_csv_path())
    destination.write_bytes(b"saved CPL")

    with pytest.raises(ValueError, match="database"):
        fabrication.generate_cpl()

    assert destination.read_bytes() == b"saved CPL"
    assert fabrication.parent.reads == 0
    if failure == "missing":
        assert not database.exists()


def test_conflicting_duplicate_corrections_preserve_output(
    modules: SimpleNamespace, library: Any, tmp_path: Path
) -> None:
    """Ambiguous persisted patterns cannot silently select one fabrication result."""
    seed_raw(library, [("Device", 90, 0, 0), ("Device", 180, 0, 0)])
    fabrication = make_fabrication(modules, fresh_library(library), tmp_path)
    destination = Path(fabrication.get_cpl_csv_path())
    destination.write_bytes(b"previous")

    with pytest.raises(ValueError, match="unresolved"):
        fabrication.generate_cpl()

    assert destination.read_bytes() == b"previous"


def test_repaired_database_reopens_and_generates_correct_top_bottom_cpl(
    modules: SimpleNamespace, library: Any, tmp_path: Path
) -> None:
    """Repair restores actual rotation, mirrored offsets, and origin subtraction."""
    seed_raw(library, [("Device", "47u", 1, 2)])
    fabrication = make_fabrication(modules, fresh_library(library), tmp_path)
    with pytest.raises(ValueError, match="unresolved"):
        fabrication.generate_cpl()
    bad_row = library.read_correction_data().rows[0]
    library.save_correction_data("Device", 90, (1, 2), rowid=bad_row.rowid)
    fabrication.parent.library = fresh_library(library)

    fabrication.generate_cpl()

    rows = read_cpl(fabrication)
    assert [row["Designator"] for row in rows] == ["U1", "U2"]
    assert [row["Layer"] for row in rows] == ["top", "bottom"]
    assert [row["Package"] for row in rows] == ["Device"] * 2
    assert [row["Val"] for row in rows] == ["Device"] * 2
    assert [float(row["Rotation"]) for row in rows] == [90, 180]
    assert [float(row["Mid X"]) for row in rows] == pytest.approx([10, 27])
    assert [float(row["Mid Y"]) for row in rows] == pytest.approx([-20, -37])


def test_preflight_snapshot_survives_storage_change_and_direct_call_rereads(
    modules: SimpleNamespace, library: Any, tmp_path: Path
) -> None:
    """One operation retains its snapshot while later direct calls validate anew."""
    seed_raw(library, [("Device", 90, 1, 2)])
    snapshot = fresh_library(library).read_correction_data().corrections
    fabrication = make_fabrication(modules, library, tmp_path)
    with closing(sqlite3.connect(library.correctionsdb_file)) as connection, connection:
        connection.execute("UPDATE correction SET rotation='47u'")

    fabrication.generate_cpl(corrections=snapshot)

    destination = Path(fabrication.get_cpl_csv_path())
    before = destination.read_bytes()
    assert [float(row["Rotation"]) for row in read_cpl(fabrication)] == [90, 180]
    with pytest.raises(ValueError, match="unresolved"):
        fabrication.generate_cpl()
    assert destination.read_bytes() == before


def test_direct_calls_refresh_valid_corrections_between_generations(
    modules, library, tmp_path
):
    """A populated matcher cache cannot hide a committed correction change."""
    library.save_correction_data("Device", 90, (0, 0))
    fabrication = make_fabrication(modules, library, tmp_path)
    fabrication.generate_cpl()
    assert [float(row["Rotation"]) for row in read_cpl(fabrication)] == [90, 180]
    fresh_library(library).save_correction_data("Device", -90, (0, 0), replace=True)

    fabrication.generate_cpl()

    assert [float(row["Rotation"]) for row in read_cpl(fabrication)] == [270, 0]


@pytest.mark.parametrize(
    "invalid",
    [
        ("Device", 90, (0, 0)),
        SimpleNamespace(pattern="Device", rotation="47u", offset=(0, 0)),
        None,
        [],
    ],
)
def test_supplied_snapshot_requires_immutable_corrections_before_output(
    modules: SimpleNamespace, library: Any, tmp_path: Path, invalid: object
) -> None:
    """Only immutable collections of validated values can enter the public boundary."""
    fabrication = make_fabrication(modules, library, tmp_path)
    destination = Path(fabrication.get_cpl_csv_path())
    destination.write_bytes(b"previous")
    valid = modules.data.Correction("valid-first", 90, (0, 0))
    supplied = [valid] if isinstance(invalid, list) else (valid, invalid)

    with pytest.raises(TypeError, match="Correction"):
        fabrication.generate_cpl(corrections=supplied)

    assert destination.read_bytes() == b"previous"
    assert fabrication.parent.reads == 0


def test_explicit_empty_snapshot_does_not_fall_back_to_storage(
    modules: SimpleNamespace, library: Any, tmp_path: Path
) -> None:
    """An intentionally empty preflight snapshot remains valid after new bad writes."""
    snapshot = library.read_correction_data().corrections
    seed_raw(library, [("Device", "47u", 0, 0)])
    fabrication = make_fabrication(modules, library, tmp_path)

    fabrication.generate_cpl(corrections=snapshot)

    rows = read_cpl(fabrication)
    assert [float(row["Rotation"]) for row in rows] == [0, 90]
    assert [float(row["Mid X"]) for row in rows] == [9, 29]
    assert [float(row["Mid Y"]) for row in rows] == [-18, -38]


@pytest.mark.parametrize("correction", [2**53 + 1, -(2**53 + 1), 2**63 - 1, -(2**63)])
@pytest.mark.parametrize("orientation", [0.0, 12.5])
def test_cpl_preserves_exact_large_correction_with_native_float_angle(
    modules: SimpleNamespace,
    library: Any,
    tmp_path: Path,
    correction: int,
    orientation: float,
) -> None:
    """Whole-degree corrections retain their modulo when KiCad returns a float."""
    library.save_correction_data("Device", correction, (0, 0))
    fabrication = make_fabrication(modules, fresh_library(library), tmp_path)
    fabrication.parent.board.footprints = [
        make_footprint("U1", "top", orientation, mm(10, 20)),
        make_footprint("U2", "bottom", orientation, mm(30, 40)),
    ]

    fabrication.generate_cpl()

    assert [float(row["Rotation"]) for row in read_cpl(fabrication)] == [
        (orientation + correction % 360) % 360,
        ((180 - orientation) % 360 + correction % 360) % 360,
    ]
    assert raw_rows(library)[0][2] == correction

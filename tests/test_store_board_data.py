"""Ordinary mappings follow native PCB state without project assignment storage."""

from contextlib import closing
from pathlib import Path
import sqlite3
from types import ModuleType
from unittest.mock import Mock

import pytest

from .store_board_support import (
    Board,
    Footprint,
    make_store,
    store_module as _store_module,
)

store_module = _store_module


def seed_legacy(path: Path) -> Path:
    """Create a conflicting old assignment using its historical on-disk schema."""
    directory = path / "jlcpcb"
    directory.mkdir(exist_ok=True)
    database = directory / "project.db"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "CREATE TABLE part_info (reference PRIMARY KEY, value TEXT, footprint TEXT, "
            "lcsc TEXT, stock NUMERIC, exclude_from_bom NUMERIC, exclude_from_pos NUMERIC)"
        )
        connection.execute(
            "INSERT INTO part_info VALUES ('R1','10k','R_0603','C999',57,0,0)"
        )
    return database


@pytest.mark.parametrize("lcsc", ["C100", ""])
@pytest.mark.parametrize("priority", [False, True])
def test_legacy_assignment_never_replaces_native_mapping(
    store_module: ModuleType, tmp_path: Path, lcsc: str, priority: bool
) -> None:
    """Populated and intentionally blank PCB fields win on every reopening."""
    path = seed_legacy(tmp_path)
    before = path.read_bytes()
    board = Board(Footprint(lcsc=lcsc))
    for _ in range(2):
        store = make_store(
            store_module, tmp_path, board, general={"lcsc_priority": priority}
        )
        assert store.get_part("R1")["lcsc"] == lcsc
        assert path.read_bytes() == before


def test_part_reads_do_not_open_or_create_project_storage(
    store_module: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing or inaccessible project DB cannot block native part reads."""
    connect = Mock(side_effect=AssertionError("part reads must not use SQLite"))
    monkeypatch.setattr(store_module.sqlite3, "connect", connect)
    store = make_store(store_module, tmp_path, Board(Footprint()))
    assert store.read_all()[0]["lcsc"] == "C100"
    assert store.get_part("R1")["lcsc"] == "C100"
    assert store.read_bom_parts()[0]["lcsc"] == "C100"
    assert not (tmp_path / "jlcpcb").exists()
    connect.assert_not_called()


def test_reads_follow_live_edits_rename_and_deletion(
    store_module: ModuleType, tmp_path: Path
) -> None:
    """Every read follows PCB edits without an importer or synchronization call."""
    footprint = Footprint()
    board = Board(footprint)
    store = make_store(store_module, tmp_path, board)
    original = store.read_all()
    footprint.lcsc = ""
    footprint.reference = "R2"
    footprint.value = "22k"
    footprint.footprint = "R_0805"
    footprint.attributes = 12
    footprint.dnp = True
    assert store.get_part("R1") is None
    row = store.get_part("R2")
    assert (row["lcsc"], row["value"], row["footprint"]) == ("", "22k", "R_0805")
    assert row["exclude_from_bom"] and row["exclude_from_pos"] and row["is_dnp"]
    assert original[0]["reference"] == "R1" and original[0]["lcsc"] == "C100"
    board.footprints.clear()
    assert store.read_all() == []
    assert store.get_part("R2") is None


def test_boards_in_one_directory_keep_distinct_assignments(
    store_module: ModuleType, tmp_path: Path
) -> None:
    """Matching references and an empty second board cannot affect the first PCB."""
    first_board = Board(Footprint("R1", "C100"), Footprint("R2", "C200"))
    first = make_store(store_module, tmp_path, first_board)
    second_board = Board(Footprint("R1", "C300"))
    second = make_store(store_module, tmp_path, second_board)
    assert [row["lcsc"] for row in first.read_all()] == ["C100", "C200"]
    assert second.get_part("R1")["lcsc"] == "C300"
    second_board.footprints.clear()
    assert second.read_all() == []
    assert first.get_part("R2")["lcsc"] == "C200"


def test_whole_board_reads_read_again_and_lookups_use_the_last_snapshot(
    store_module: ModuleType, tmp_path: Path
) -> None:
    """Every whole-board read asks the window to read the board; a lookup does not."""
    store = make_store(store_module, tmp_path, Board(Footprint()))
    store.read_all()
    store.read_bom_parts()
    store.get_assembly_enrichment_targets()
    assert (store.parent.reads, store.parent.held_reads) == (3, 0)
    assert store.get_part("R1")["lcsc"] == "C100"
    assert store.set_assembly_metadata("R1", "SMT", 2)
    assert (store.parent.reads, store.parent.held_reads) == (3, 2)
    store.parent._read_board = Mock(side_effect=RuntimeError("board changed"))
    with pytest.raises(RuntimeError, match="board changed"):
        store.read_all()
    store.parent._held_board = Mock(side_effect=RuntimeError("board changed"))
    with pytest.raises(RuntimeError, match="board changed"):
        store.get_part("R1")


def test_bom_groups_one_captured_native_snapshot_and_filters_population(
    store_module: ModuleType, tmp_path: Path
) -> None:
    """BOM preparation preserves captured IDs, flags and values after later edits."""
    footprints = [Footprint(ref) for ref in ("R10", "R2", "R1", "R3", "R4", "R5")]
    footprints[2].value = "22k"
    footprints[3].lcsc = ""
    footprints[4].attributes = 8
    footprints[5].dnp = True
    store = make_store(store_module, tmp_path, Board(*footprints))
    snapshot = store.read_all()
    assert [row["reference"] for row in snapshot] == [
        "R1",
        "R2",
        "R3",
        "R4",
        "R5",
        "R10",
    ]
    expected = [
        {"value": "10k", "footprint": "R_0603", "lcsc": "C100", "refs": "R10,R2"},
        {"value": "22k", "footprint": "R_0603", "lcsc": "C100", "refs": "R1"},
        {"value": "10k", "footprint": "R_0603", "lcsc": "", "refs": "R3"},
    ]
    assert store.read_bom_parts() == expected
    footprints[0].lcsc = "C200"
    footprints[1].dnp = True
    assert store.read_bom_parts(parts=snapshot) == expected
    assert (
        store.read_bom_parts(parts=snapshot, include_unassigned=False) == expected[:-1]
    )
    assert store.read_bom_parts(parts=[]) == []
    assert store.read_bom_parts() != expected


def test_panel_copies_name_their_reference_once_in_the_bom(
    store_module: ModuleType, tmp_path: Path
) -> None:
    """A panel repeats R1 on every board; JLC takes each designator once."""
    board = Board(Footprint(), Footprint("R2"), Footprint())
    store = make_store(store_module, tmp_path, board)
    assert store.read_bom_parts() == [
        {"value": "10k", "footprint": "R_0603", "lcsc": "C100", "refs": "R1,R2"}
    ]


@pytest.mark.parametrize("logo_first", [True, False])
def test_a_logo_comes_before_the_part_that_shares_its_reference(
    store_module: ModuleType, tmp_path: Path, logo_first: bool
) -> None:
    """The window keeps the last row of a reference for its price and details."""
    logo = Footprint("REF**", lcsc="")
    logo.pads = []
    footprints = [logo, Footprint("REF**")]
    board = Board(*footprints if logo_first else reversed(footprints), Footprint("A1"))
    store = make_store(store_module, tmp_path, board)
    assert [(row["reference"], row["lcsc"]) for row in store.read_all()] == [
        ("A1", "C100"),
        ("REF**", ""),
        ("REF**", "C100"),
    ]


def test_bom_grouping_reads_parts_given_once_through(
    store_module: ModuleType, tmp_path: Path
) -> None:
    """Checking the copies must not use up parts that can be read only once."""
    store = make_store(
        store_module, tmp_path, Board(Footprint(), Footprint("R2"), Footprint())
    )
    assert store.read_bom_parts(iter(store.read_all())) == store.read_bom_parts()


@pytest.mark.parametrize("attributes", [4, 8])
def test_copies_kept_in_one_output_must_still_match(
    store_module: ModuleType, tmp_path: Path, attributes: int
) -> None:
    """Copies excluded from the BOM or the CPL alone still reach the other."""
    first, second = Footprint(), Footprint(lcsc="C200")
    first.attributes = second.attributes = attributes
    store = make_store(store_module, tmp_path, Board(first, second))
    with pytest.raises(ValueError, match="don't match: R1\\."):
        store.read_bom_parts()


def test_copies_left_out_of_both_outputs_need_not_match(
    store_module: ModuleType, tmp_path: Path
) -> None:
    """Logos still named REF** are in neither output, so they take no part."""
    logos = [Footprint("REF**", lcsc="") for _ in range(3)]
    logos[0].footprint, logos[0].attributes = "Logo_OSHW", 12
    logos[1].footprint, logos[1].attributes = "Logo_KiCad", 12
    logos[2].value, logos[2].dnp = "Art", True
    store = make_store(store_module, tmp_path, Board(Footprint(), *logos))
    assert store.read_bom_parts() == [
        {"value": "10k", "footprint": "R_0603", "lcsc": "C100", "refs": "R1"}
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"lcsc": "C200"},
        {"lcsc": ""},
        {"value": "22k"},
        {"footprint": "R_0805"},
        {"attributes": 8},
        {"attributes": 4},
        {"dnp": True},
    ],
)
def test_copies_that_disagree_cannot_collapse_into_one_bom_row(
    store_module: ModuleType, tmp_path: Path, change: dict[str, object]
) -> None:
    """Footprints sharing a reference must agree, or no BOM is grouped at all."""
    copy = Footprint()
    for name, value in change.items():
        setattr(copy, name, value)
    store = make_store(store_module, tmp_path, Board(Footprint(), copy))
    with pytest.raises(ValueError, match="don't match: R1\\."):
        store.read_bom_parts()


@pytest.mark.parametrize(
    "change",
    [
        {"library": "LibB"},
        {"pads": ["smd", "smd", "smd"]},
        {"pads": ["pth", "smd"]},
    ],
)
def test_copies_must_be_one_footprint_not_just_one_name(
    store_module: ModuleType, tmp_path: Path, change: dict[str, object]
) -> None:
    """Unassigned J1s named Power in two libraries could share a part (#965)."""
    first, copy = Footprint("J1", lcsc=""), Footprint("J1", lcsc="")
    for footprint in (first, copy):
        footprint.value, footprint.footprint = "DC IN", "Power"
        footprint.pads = ["smd", "smd"]
    for name, value in change.items():
        setattr(copy, name, value)
    store = make_store(store_module, tmp_path, Board(first, copy))
    with pytest.raises(ValueError, match="don't match: J1\\."):
        store.read_bom_parts()


@pytest.mark.parametrize("reference", ["", "?", "*"])
def test_unlisted_references_are_not_looked_up(
    store_module: ModuleType, tmp_path: Path, reference: str
) -> None:
    """References the parts list does not show need no board read at all."""
    footprint = Footprint(reference)
    store = make_store(store_module, tmp_path, Board(footprint, Footprint("R2")))
    assert store.get_part(reference) is None
    assert store.parent.held_reads == 0
    assert [row["reference"] for row in store.read_all()] == ["R2"]
    assert store.get_part("R99") is None

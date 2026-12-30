"""Ordinary exports use one board-derived mapping for every assembly artifact."""

from copy import copy
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from tests.fabrication_test_support import (
    make_exporter,
    make_footprint,
    mm,
    modules as fabrication_modules,
)

modules = fabrication_modules


@pytest.fixture
def runtime(modules: SimpleNamespace, tmp_path: Path) -> SimpleNamespace:
    """Construct a real exporter and store over two parts a test can edit."""
    footprints = [
        make_footprint(reference, "top", 0, mm(10, 20)) for reference in ("R1", "R2")
    ]
    for footprint, value in zip(footprints, ("10k", "20k")):
        footprint.value, footprint.lcsc = value, "C111"
    exporter = make_exporter(modules, tmp_path, *footprints)
    board = exporter.parent.board
    board.aux_origin_nm = mm(1, 2)
    return SimpleNamespace(
        exporter=exporter,
        parent=exporter.parent,
        board=board,
        footprints=board.footprints,
        corrections=(
            modules.data.LcscCorrection("C111", 90, (0, 0)),
            modules.data.LcscCorrection("C222", 180, (0, 0)),
        ),
    )


def test_mapping_change_cannot_mix_bom_with_prepared_cpl(
    runtime: SimpleNamespace,
) -> None:
    """A changed native assignment rejects writes before an old file is opened."""
    exporter = runtime.exporter
    exporter.begin_ordinary_generation(runtime.corrections)
    placements = exporter.prepare_cpl()
    assert [row[5] for row in placements] == [90, 90]
    assert exporter.get_part_consistency_warnings() == {
        "C111": {"10k": ["R1"], "20k": ["R2"]}
    }
    previous = Path(exporter.get_bom_csv_path())
    previous.write_text("previous BOM\n")

    runtime.footprints[0].lcsc = "C222"

    assert [group.lcsc for group in exporter.output_snapshot.bom_groups] == [
        "C111",
        "C111",
    ]
    with pytest.raises(RuntimeError, match="changed.*generation"):
        exporter.generate_bom()
    assert previous.read_text() == "previous BOM\n"
    with pytest.raises(RuntimeError, match="changed.*generation"):
        exporter.write_cpl(placements)
    assert not Path(exporter.get_cpl_csv_path()).exists()


@pytest.mark.parametrize(
    ("field", "changed"),
    [("library", "LibB"), ("pads", ["smd"] * 3), ("pads", ["smd", "pth"])],
    ids=["library", "pad-count", "through-hole"],
)
def test_a_copy_changed_after_capture_is_refused_before_files_open(
    runtime: SimpleNamespace, field: str, changed: Any
) -> None:
    """A panel copy that stops matching its twin mid-generation writes nothing."""
    for footprint in runtime.footprints:
        footprint.reference, footprint.value = "R1", "10k"
        footprint.library, footprint.pads = "LibA", ["smd", "smd"]
    exporter = runtime.exporter
    exporter.begin_ordinary_generation(runtime.corrections)
    placements = exporter.prepare_cpl()
    previous = Path(exporter.get_bom_csv_path())
    previous.write_text("previous BOM\n")

    setattr(runtime.footprints[1], field, changed)

    with pytest.raises(ValueError, match="don't match: R1\\."):
        exporter.generate_bom()
    assert previous.read_text() == "previous BOM\n"
    with pytest.raises(ValueError, match="don't match: R1\\."):
        exporter.write_cpl(placements)
    assert not Path(exporter.get_cpl_csv_path()).exists()
    exporter.end_ordinary_generation()


def test_generation_end_discards_mapping_and_refreshes_correction_choice(
    runtime: SimpleNamespace,
) -> None:
    """Reusing an exporter after cancellation captures the new board assignment."""
    exporter = runtime.exporter
    exporter.begin_ordinary_generation(runtime.corrections)
    runtime.footprints[0].lcsc = "C222"
    exporter.end_ordinary_generation()
    assert exporter.output_snapshot is None

    exporter.begin_ordinary_generation(runtime.corrections)

    assert [row[3] for row in exporter.prepare_bom()] == ["C222", "C111"]
    assert [row[5] for row in exporter.prepare_cpl()] == [180, 90]
    assert exporter.get_part_consistency_warnings() == {}
    exporter.end_ordinary_generation()


@pytest.mark.parametrize(
    ("field", "changed"),
    [
        ("value", "30k"),
        ("attributes", 8),  # excluded from the BOM
        ("attributes", 4),  # excluded from the placement file
        ("dnp", True),
    ],
)
def test_assembly_state_changes_reject_captured_output(
    runtime: SimpleNamespace, field: str, changed: Any
) -> None:
    """Values and each assembly flag are part of the frozen source contract."""
    exporter = runtime.exporter
    exporter.begin_ordinary_generation(runtime.corrections)
    setattr(runtime.footprints[0], field, changed)
    with pytest.raises(RuntimeError, match="changed.*generation"):
        exporter.validate_generation()


@pytest.mark.parametrize("plot", ["generate_geber", "generate_excellon"])
def test_another_board_opened_since_is_not_plotted(
    runtime: SimpleNamespace, tmp_path: Path, plot: str
) -> None:
    """The backend plots whichever board is open, so each plot checks it first."""
    exporter = runtime.exporter
    exporter.backend = MagicMock()
    exporter.begin_ordinary_generation(runtime.corrections)
    previous = Path(exporter.gerberdir) / "previous.gbr"
    previous.write_bytes(b"previous copper")

    runtime.board.file_name = str(tmp_path / "another.kicad_pcb")

    with pytest.raises(RuntimeError, match="changed.*generation"):
        getattr(exporter, plot)()
    assert exporter.backend.mock_calls == []
    assert previous.read_bytes() == b"previous copper"


def test_catalog_refresh_does_not_invalidate_board_mapping(
    runtime: SimpleNamespace,
) -> None:
    """Supplier facts are not native assembly state and cannot invalidate exports."""
    exporter = runtime.exporter
    exporter.begin_ordinary_generation(runtime.corrections)
    runtime.parent.store.assembly_metadata.merge("C111", "SMT", 1)
    exporter.validate_generation()
    exporter.generate_bom()
    assert Path(exporter.get_bom_csv_path()).is_file()


def test_board_context_is_validated_before_capture_and_writes(
    runtime: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A modeless window cannot export after its editor ownership guard fails."""
    exporter = runtime.exporter
    exporter.begin_ordinary_generation(runtime.corrections)

    def changed_board() -> None:
        """Refuse the read, as the window does once the editor's board is replaced."""
        raise RuntimeError("Board ownership changed")

    monkeypatch.setattr(runtime.parent, "_read_board", changed_board)
    with pytest.raises(RuntimeError, match="Board ownership changed"):
        exporter.generate_bom()
    assert not Path(exporter.get_bom_csv_path()).exists()
    exporter.end_ordinary_generation()
    with pytest.raises(RuntimeError, match="Board ownership changed"):
        exporter.begin_ordinary_generation(runtime.corrections)
    assert exporter.output_snapshot is None


@pytest.mark.parametrize("include,references", [(True, ["R1", "R2"]), (False, ["R1"])])
def test_parts_without_an_lcsc_number_are_listed_only_when_asked_for(
    runtime: SimpleNamespace, include: bool, references: list[str]
) -> None:
    """One setting decides for the BOM and the placement file alike."""
    runtime.footprints[1].lcsc = ""
    runtime.parent.settings = {"gerber": {"lcsc_bom_cpl": include}}
    output = runtime.exporter.begin_ordinary_generation(())
    listed = [name for group in output.bom_groups for name in group.references]
    assert listed == [row[0] for row in output.cpl_rows] == references


def test_each_direct_output_reads_the_board_again(runtime: SimpleNamespace) -> None:
    """Outside a generation, a footprint deleted in KiCad is in neither file."""
    exporter = runtime.exporter
    assert [group.references for group in exporter.prepare_bom()] == [("R1",), ("R2",)]
    assert [row[0] for row in exporter.prepare_cpl(())] == ["R1", "R2"]
    del runtime.footprints[1]
    assert [group.references for group in exporter.prepare_bom()] == [("R1",)]
    assert [row[0] for row in exporter.prepare_cpl(())] == ["R1"]


def test_rows_and_placements_come_from_one_read_and_one_check(
    runtime: SimpleNamespace,
) -> None:
    """An edit between two reads cannot give the BOM and CPL different boards."""
    runtime.exporter.begin_ordinary_generation(runtime.corrections)
    assert runtime.parent.reads == 2
    runtime.exporter.validate_generation()
    assert runtime.parent.reads == 3
    assert runtime.parent.held_reads == 0


def test_capture_failure_does_not_leave_active_snapshot(
    runtime: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing source check remains retryable without stale captured rows."""
    exporter = runtime.exporter
    original = runtime.parent._read_board
    reads = []

    def read_during_edit() -> Any:
        """Model a native edit between initial capture and source verification."""
        reads.append(True)
        if len(reads) == 2:
            runtime.footprints[0].lcsc = "C222"
        return original()

    monkeypatch.setattr(runtime.parent, "_read_board", read_during_edit)
    with pytest.raises(RuntimeError, match="changed.*generation"):
        exporter.begin_ordinary_generation(runtime.corrections)
    assert exporter.output_snapshot is None

    exporter.begin_ordinary_generation(runtime.corrections)
    assert exporter.prepare_bom()[0][3] == "C222"


def test_duplicate_references_reject_export_even_when_one_is_bom_excluded(
    runtime: SimpleNamespace,
) -> None:
    """A POS-included duplicate cannot borrow another footprint's assignment."""
    first, second = runtime.footprints
    first.attributes = 8  # excluded from the BOM
    second.reference, second.lcsc = "R1", "C222"

    with pytest.raises(ValueError, match="don't match: R1\\."):
        runtime.exporter.begin_ordinary_generation(runtime.corrections)

    assert runtime.exporter.output_snapshot is None
    assert not Path(runtime.exporter.get_bom_csv_path()).exists()
    assert not Path(runtime.exporter.get_cpl_csv_path()).exists()


def test_a_reference_with_a_comma_is_refused_before_files_open(
    runtime: SimpleNamespace,
) -> None:
    """One footprint named R90,R91 can't order two parts, one of them left off."""
    joined, absent = runtime.footprints
    joined.reference, joined.value = "R90,R91", "20k"
    absent.reference, absent.dnp = "R90", True
    exporter = runtime.exporter
    previous = Path(exporter.get_bom_csv_path())
    previous.write_text("previous BOM\n")

    with pytest.raises(ValueError, match="comma.*: 'R90,R91'\\."):
        exporter.begin_ordinary_generation(runtime.corrections)
    assert exporter.output_snapshot is None
    with pytest.raises(ValueError, match="comma.*: 'R90,R91'\\."):
        exporter.generate_bom()
    assert previous.read_text() == "previous BOM\n"


def test_every_reference_with_a_comma_is_named_once(runtime: SimpleNamespace) -> None:
    """One refusal names them all: a panel's copies, and a part with no number."""
    first, second = runtime.footprints
    first.reference, second.reference, second.lcsc = "R90,R91", "C1,C2", ""
    runtime.footprints.append(copy(first))

    with pytest.raises(ValueError, match="comma.*: 'C1,C2'; 'R90,R91'\\."):
        runtime.exporter.begin_ordinary_generation(runtime.corrections)


@pytest.mark.parametrize(
    ("changes", "placed"),
    [
        ({"dnp": True}, ["R2"]),
        ({"attributes": 8}, ["R2", "R90,R91"]),  # excluded from the BOM
        ({"lcsc": ""}, ["R2"]),
    ],
    ids=["dnp", "excluded", "unassigned"],
)
def test_a_part_left_out_of_the_bom_can_have_a_comma_in_its_reference(
    runtime: SimpleNamespace, changes: dict[str, Any], placed: list[str]
) -> None:
    """Only a reference the BOM would list has to be free of commas."""
    first = runtime.footprints[0]
    first.reference = "R90,R91"
    for field, changed in changes.items():
        setattr(first, field, changed)
    runtime.parent.settings = {"gerber": {"lcsc_bom_cpl": False}}

    output = runtime.exporter.begin_ordinary_generation(runtime.corrections)

    assert [group.references for group in output.bom_groups] == [("R2",)]
    assert [row[0] for row in output.cpl_rows] == placed
    runtime.exporter.end_ordinary_generation()


@pytest.mark.parametrize(
    "flags",
    [((12, False), (12, False)), ((12, False), (0, True)), ((0, True), (0, True))],
    ids=["excluded", "excluded-and-dnp", "dnp"],
)
def test_copies_left_out_of_both_outputs_generate_and_are_not_placed(
    runtime: SimpleNamespace, flags: tuple[tuple[int, bool], ...]
) -> None:
    """Two different logos still named REF** take no part, so they don't conflict."""
    for footprint, name, (attributes, dnp) in zip(
        runtime.footprints, ("Logo_OSHW", "Logo_KiCad"), flags
    ):
        footprint.reference, footprint.footprint = "REF**", name
        footprint.attributes, footprint.dnp = attributes, dnp

    output = runtime.exporter.begin_ordinary_generation(runtime.corrections)

    assert output.cpl_rows == ()
    runtime.exporter.end_ordinary_generation()


def _draw(footprint: Any, reference: str, name: str) -> None:
    """Make a footprint a drawing: no pads, no part number, included in both files."""
    footprint.reference, footprint.footprint, footprint.lcsc = reference, name, ""
    footprint.pads = []


def test_logos_and_qr_codes_are_in_neither_file(
    runtime: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """Issue #986: artwork nobody excluded stops nothing, and the log says it is left out."""
    drawings = [copy(runtime.footprints[1]) for _ in range(3)]
    for footprint, reference, name in zip(
        drawings, ("REF**", "REF**", "QR*****"), ("ESD-Logo", "Copper-Logo", "QR")
    ):
        _draw(footprint, reference, name)
    runtime.footprints.extend(drawings)

    with caplog.at_level("INFO"):
        output = runtime.exporter.begin_ordinary_generation(runtime.corrections)

    assert [group.references for group in output.bom_groups] == [("R1",), ("R2",)]
    assert [row[0] for row in output.cpl_rows] == ["R1", "R2"]
    assert (
        "Left out of the BOM and CPL, with no pads, LCSC number or MPN: "
        "QR***** (QR), REF** (ESD-Logo), REF** (Copper-Logo)"
    ) in caplog.messages
    runtime.exporter.end_ordinary_generation()


def test_a_padless_part_whose_number_names_no_part_is_warned_about(
    runtime: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """It is left out like a logo, but somebody typed a part number for it."""
    screw, logo, excluded = (copy(runtime.footprints[1]) for _ in range(3))
    _draw(screw, "H9", "Screw")
    _draw(logo, "REF**", "Logo")
    _draw(excluded, "H10", "Screw")
    screw.lcsc = excluded.lcsc = "C123, C456"
    excluded.attributes = 12
    runtime.footprints.extend((screw, logo, excluded))

    with caplog.at_level("INFO"):
        output = runtime.exporter.begin_ordinary_generation(runtime.corrections)

    assert [row[0] for row in output.cpl_rows] == ["R1", "R2"]
    assert [
        (record.levelname, record.getMessage())
        for record in caplog.records
        if "Left out" in record.getMessage()
    ] == [
        (
            "INFO",
            "Left out of the BOM and CPL, with no pads, LCSC number or MPN: "
            "REF** (Logo)",
        ),
        (
            "WARNING",
            "Left out of the BOM and CPL, with no pads and a part number that is "
            'neither one LCSC number nor an MPN: H9 (Screw, "C123, C456"). Give '
            "a footprint an LCSC number or an MPN to include it.",
        ),
    ]
    runtime.exporter.end_ordinary_generation()


def test_artwork_the_user_excluded_is_not_reported(
    runtime: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """Its own flags already say it is in neither file."""
    _draw(runtime.footprints[1], "REF**", "Logo")
    runtime.footprints[1].attributes = 12

    with caplog.at_level("INFO"):
        runtime.exporter.begin_ordinary_generation(runtime.corrections)

    assert not [text for text in caplog.messages if "Left out" in text]
    runtime.exporter.end_ordinary_generation()


def test_artwork_given_a_pad_after_capture_stops_the_files(
    runtime: SimpleNamespace,
) -> None:
    """It became a part the captured BOM and CPL lack."""
    exporter, drawing = runtime.exporter, runtime.footprints[1]
    _draw(drawing, "REF**", "Logo")
    exporter.begin_ordinary_generation(runtime.corrections)

    drawing.pads = ["npth"]

    with pytest.raises(RuntimeError, match="changed.*generation"):
        exporter.generate_bom()
    exporter.end_ordinary_generation()


def _fit_heatsinks(runtime: SimpleNamespace, *fields: dict[str, str]) -> None:
    """Make the board's footprints padless HS1s, 10 mm apart, with these fields."""
    for index, (footprint, own) in enumerate(zip(runtime.footprints, fields), 1):
        footprint.reference, footprint.value = "HS1", "Heatsink"
        footprint.pads, footprint.fields = [], own
        footprint.position_nm = mm(10 * index, 20)


def test_heatsinks_sharing_a_reference_need_the_same_mpn(
    runtime: SimpleNamespace,
) -> None:
    """The MPN is all that says which part each one is."""
    exporter = runtime.exporter
    _fit_heatsinks(runtime, {"MPN": "HS-A"}, {"MPN": "HS-B"})
    with pytest.raises(ValueError, match="which differ in MPN"):
        exporter.begin_ordinary_generation(runtime.corrections)
    assert exporter.output_snapshot is None

    _fit_heatsinks(runtime, {"MPN": "HS-A"}, {"MPN": "HS-A"})
    output = exporter.begin_ordinary_generation(runtime.corrections)

    assert [group.references for group in output.bom_groups] == [("HS1",)]
    assert [row[0] for row in output.cpl_rows] == ["HS1", "HS1"]
    exporter.end_ordinary_generation()


@pytest.mark.parametrize("traded", ["position_nm", "orientation_deg"])
def test_a_part_trading_places_with_artwork_stops_the_files(
    runtime: SimpleNamespace, traded: str
) -> None:
    """Both share HS1, so the board has the same parts and the same places as before."""
    exporter, (part, drawing) = runtime.exporter, runtime.footprints
    _fit_heatsinks(runtime, {"LCSC": "C111"}, {})
    if traded == "orientation_deg":
        drawing.position_nm = part.position_nm
        part.orientation_deg = 90.0
    exporter.begin_ordinary_generation(runtime.corrections)
    placements = exporter.prepare_cpl()

    was = getattr(part, traded), getattr(drawing, traded)
    assert was[0] != was[1]
    setattr(drawing, traded, was[0])
    setattr(part, traded, was[1])

    with pytest.raises(RuntimeError, match="changed.*generation"):
        exporter.write_cpl(placements)
    assert not Path(exporter.get_cpl_csv_path()).exists()
    with pytest.raises(RuntimeError, match="changed.*generation"):
        exporter.generate_bom()
    exporter.end_ordinary_generation()


def test_panel_copies_each_get_a_placement(runtime: SimpleNamespace) -> None:
    """A panel repeats R1 on every board; each agreeing copy is placed where it is."""
    second = runtime.footprints[1]
    second.reference, second.value = "R1", "10k"
    second.position_nm = mm(30, 40)

    output = runtime.exporter.begin_ordinary_generation(runtime.corrections)

    assert [(row[0], row[3], row[4]) for row in output.cpl_rows] == [
        ("R1", "9.000000", "-18.000000"),
        ("R1", "29.000000", "-38.000000"),
    ]
    runtime.exporter.end_ordinary_generation()


@pytest.mark.parametrize(
    ("target", "field", "changed"),
    [
        ("board", "file_name", "different.kicad_pcb"),
        ("board", "aux_origin_nm", mm(1, 3)),
        ("footprint", "position_nm", mm(30, 40)),
        ("footprint", "orientation_deg", 90.0),
        ("footprint", "side", "bottom"),
    ],
)
def test_filename_or_geometry_changes_invalidate_capture(
    runtime: SimpleNamespace, target: str, field: str, changed: Any
) -> None:
    """Output filenames and physical placement must still belong to the capture."""
    exporter = runtime.exporter
    exporter.begin_ordinary_generation(runtime.corrections)
    setattr(
        runtime.board if target == "board" else runtime.footprints[0], field, changed
    )

    with pytest.raises(RuntimeError, match="changed.*generation"):
        exporter.validate_generation()

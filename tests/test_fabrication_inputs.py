"""Exercise saved-board fabrication without an editor or a parts-list window."""

import csv
from pathlib import Path
from zipfile import ZipFile

import pytest

from tests.wx_harness import load_siblings


def test_export_uses_the_supplied_inputs_and_private_directory(tmp_path: Path) -> None:
    """Read actual store rows and write every file away from the project tree."""
    source = tmp_path / "project"
    source.mkdir()
    board = source / "board.kicad_pcb"
    board.write_bytes(b"saved")
    scratch = tmp_path / "scratch"
    lookups = []

    def lookup(code: str) -> dict[str, str]:
        lookups.append(code)
        return {"manufacturer": "ABC", "part_no": "123"}

    with load_siblings(
        "_fabrication_inputs", ("fabrication", "store", "kicad_backend.fake"), {}
    ) as modules:
        fake = modules["kicad_backend.fake"]
        backend = fake.FakeBackend(
            [
                fake.component("R1", value="10k", fields={"LCSC": "C123"}),
                fake.component("R2", value="20k"),
            ],
            info=fake.board_info(str(board)),
        )
        inputs = modules["fabrication"].FabricationInputs(
            settings={
                "gerber": {
                    "plot_references": False,
                    "lcsc_bom_cpl": False,
                    "bom_manufacturer_columns": True,
                }
            },
            _read_board=backend.snapshot,
            _held_board=backend.snapshot,
        )
        inputs.store = modules["store"].Store(inputs, str(source))
        exporter = modules["fabrication"].Fabrication(
            inputs, backend, directory=scratch, lookup=lookup
        )
        exporter.begin_ordinary_generation(())
        try:
            exporter.generate_geber()
            exporter.generate_excellon()
            exporter.zip_gerber_excellon()
            exporter.generate_bom()
            exporter.generate_cpl()
        finally:
            exporter.end_ordinary_generation()

    assert list(source.iterdir()) == [board]
    assert board.read_bytes() == b"saved"
    assert not backend.gerber_jobs[0].plot_references
    assert (scratch / "gerber" / "board-CuTop.gbr").is_file()
    with ZipFile(scratch / "GERBER-board.zip") as archive:
        assert {"board-CuTop.gbr", "board-PTH.drl"} <= set(archive.namelist())
    with (scratch / "BOM-board.csv").open(newline="", encoding="utf-8") as stream:
        _, row = csv.reader(stream)
        assert row == ["10k", "R1", "Footprint", "C123", "1", "ABC", "123"]
    with (scratch / "CPL-board.csv").open(newline="", encoding="utf-8") as stream:
        assert [row["Designator"] for row in csv.DictReader(stream)] == ["R1"]
    assert lookups == ["C123"]


def test_export_requires_explicit_corrections_and_rechecks_the_board(
    tmp_path: Path,
) -> None:
    """A direct placement call cannot assume missing rules mean zero corrections."""
    with load_siblings(
        "_fabrication_inputs", ("fabrication", "store", "kicad_backend.fake"), {}
    ) as modules:
        fake = modules["kicad_backend.fake"]
        backend = fake.FakeBackend([fake.component("R1", value="10k")])
        inputs = modules["fabrication"].FabricationInputs(
            {}, backend.snapshot, backend.snapshot
        )
        inputs.store = modules["store"].Store(inputs, str(tmp_path))
        exporter = modules["fabrication"].Fabrication(
            inputs, backend, directory=tmp_path
        )
        with pytest.raises(ValueError, match="corrections"):
            exporter.generate_cpl()
        exporter.begin_ordinary_generation(())
        backend.components = ()
        with pytest.raises(RuntimeError, match="changed during generation"):
            exporter.generate_bom()
        assert not list(tmp_path.glob("*.csv"))


def test_private_export_never_clears_an_existing_plot_directory(tmp_path: Path) -> None:
    """Refuse a reused scratch path before the plotter can remove other files."""
    existing = tmp_path / "gerber" / "other.gbr"
    existing.parent.mkdir()
    existing.write_bytes(b"another board")
    with (
        load_siblings(
            "_fabrication_inputs", ("fabrication", "kicad_backend.fake"), {}
        ) as modules,
        pytest.raises(FileExistsError),
    ):
        modules["fabrication"].Fabrication(
            None,
            modules["kicad_backend.fake"].FakeBackend(),
            directory=tmp_path,
        )
    assert existing.read_bytes() == b"another board"

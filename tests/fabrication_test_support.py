"""Isolated production placement modules and board builders for export tests."""

from collections.abc import Iterator
import csv
import importlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from tests.correction_test_support import make_library
from tests.store_board_support import Board, Footprint, make_store
from tests.wx_harness import load_correction_modules


def mm(x: float, y: float) -> tuple[int, int]:
    """Return a point given in millimetres in the board's nanometres."""
    return round(x * 1_000_000), round(y * 1_000_000)


@pytest.fixture
def modules() -> Iterator[SimpleNamespace]:
    """Keep real storage and placement modules registered with one set of doubles."""
    with load_correction_modules(
        package="fabrication_correction_recovery_tests",
        pcbnew=MagicMock(),
        names=("fabrication", "placements"),
    ) as loaded:
        yield loaded


@pytest.fixture
def library(modules: SimpleNamespace, tmp_path: Path) -> Any:
    """Create actual SQLite correction storage away from user databases."""
    return make_library(modules.library, tmp_path)


def make_footprint(
    reference: str,
    side: str = "top",
    rotation: float = 0,
    position_nm: tuple[int, int] = (0, 0),
) -> Footprint:
    """Place one assigned device; it has no pads, so its anchor places it."""
    footprint = Footprint(reference, "C123")
    footprint.value = footprint.footprint = "Device"
    footprint.side = side
    footprint.orientation_deg = float(rotation)
    footprint.position_nm = position_nm
    return footprint


def make_exporter(
    modules: SimpleNamespace,
    folder: Path,
    *footprints: Footprint,
    **settings: Any,
) -> Any:
    """Create a real generator and store over a board of ``footprints``.

    ``exporter.parent.board`` is that board: a test edits it as the user would
    in the PCB editor. The generator's own backend answers only where the
    board is saved, so a BOM or CPL step that asked it for more would fail.
    """
    board = Board(*footprints)
    board.file_name = str(folder / "board.kicad_pcb")
    store = importlib.import_module(f"{modules.package_name}.store")
    made = make_store(store, folder, board, **settings)
    made.parent.store = made
    fake = made.parent.fake
    return modules.fabrication.Fabrication(
        made.parent, SimpleNamespace(info=lambda: fake.board_info(board.file_name))
    )


def make_fabrication(modules: SimpleNamespace, library: Any, tmp_path: Path) -> Any:
    """Create a real generator for one top and one bottom footprint."""
    exporter = make_exporter(
        modules,
        tmp_path,
        make_footprint("U1", "top", 0, mm(10, 20)),
        make_footprint("U2", "bottom", 90, mm(30, 40)),
    )
    exporter.parent.board.aux_origin_nm = mm(1, 2)
    exporter.parent.library = library
    return exporter


def read_cpl(fabrication: Any) -> list[dict[str, str]]:
    """Read the actual generated CSV through a fresh file handle."""
    with Path(fabrication.get_cpl_csv_path()).open(newline="") as stream:
        return list(csv.DictReader(stream))


def longest_bom_line(fabrication: Any) -> int:
    """Return the UTF-8 byte length of the written BOM's longest line."""
    text = Path(fabrication.get_bom_csv_path()).read_text(encoding="utf-8")
    return max(len(line.encode("utf-8")) for line in text.splitlines())

"""How the SWIG backend saves the board and runs KiCad's design rule check."""

from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from .swig_doubles import Board, editor
from .wx_harness import load_siblings


@pytest.fixture
def opened() -> Iterator[SimpleNamespace]:
    """Open a board whose saves and checks are recorded, and succeed."""
    board = Board([])
    board.Save = MagicMock(return_value=True)
    pcbnew = editor(board)
    pcbnew.WriteDRCReport = MagicMock(return_value=True)
    with load_siblings("_swig_drc_tests", ("kicad_backend.swig",), {}) as loaded:
        yield SimpleNamespace(
            backend=loaded["kicad_backend.swig"].SwigBackend(pcbnew),
            BackendError=loaded["kicad_backend.swig"].BackendError,
            board=board,
            pcbnew=pcbnew,
        )


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("EDA_UNITS_MILLIMETRES", id="kicad-7-to-9.0.0"),
        pytest.param("EDA_UNITS_MM", id="kicad-9.0.1-and-later"),
    ],
)
def test_the_report_is_in_millimetres(opened: SimpleNamespace, name: str) -> None:
    """Each KiCad gets its own value for them, under the name it has."""
    setattr(opened.pcbnew, name, "mm")

    opened.backend.run_drc("drc.rpt")

    opened.pcbnew.WriteDRCReport.assert_called_once_with(
        opened.board, "drc.rpt", "mm", False
    )


def test_a_check_kicad_could_not_run_is_an_error(opened: SimpleNamespace) -> None:
    """KiCad returns False for it."""
    opened.pcbnew.EDA_UNITS_MM = 1
    opened.pcbnew.WriteDRCReport.return_value = False

    with pytest.raises(opened.BackendError, match="WriteDRCReport returned failure"):
        opened.backend.run_drc("drc.rpt")


def test_a_save_kicad_refused_is_an_error(opened: SimpleNamespace) -> None:
    """KiCad returns False for it, and the file holds an older board."""
    file_name = opened.board.GetFileName()
    opened.backend.save()
    opened.board.Save.assert_called_once_with(file_name)
    opened.board.Save.return_value = False

    with pytest.raises(opened.BackendError, match=f"KiCad did not save {file_name}"):
        opened.backend.save()

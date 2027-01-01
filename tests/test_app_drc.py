"""The session saves the board and runs KiCad's design rule check on it."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from .app_support import app

__all__ = ["app"]

REPORT = """** Found 2 DRC violations **
[clearance]: Clearance violation (netclass 'Default' clearance 0.2000 mm)
    Rule: netclass 'Default'; error
[silk_overlap]: Silkscreen overlap
    Rule: board setup constraints silk; warning

** End of Report **
"""


@pytest.fixture
def session(app: SimpleNamespace, tmp_path: Path) -> Any:
    """Open a saved board whose check finds an error, with the check forced."""
    made = app.session(
        app.fake.component("R1"), settings={"gerber": {"force_drc": True}}
    )
    made.backend.board = app.fake.board_info(str(tmp_path / "board.kicad_pcb"))
    made.backend.drc_report = REPORT
    return made


def test_an_error_is_one_red_finding(session: Any, tmp_path: Path) -> None:
    """The board is saved first, and the report is not left in its folder."""
    (finding,) = session.drc_findings()

    assert (finding.severity.name, finding.check) == ("ERROR", "DRC")
    assert finding.title == "DRC found 1 error violation"
    assert "[clearance]: Clearance violation" in finding.detail
    assert session.backend.saves == 1
    assert list(tmp_path.iterdir()) == []


def test_a_clean_board_has_no_findings(session: Any) -> None:
    """Warnings are KiCad's to show."""
    session.backend.drc_report = REPORT.replace("; error", "; warning")

    assert session.drc_findings() == []


@pytest.mark.parametrize("settings", [{}, {"gerber": {"force_drc": False}}])
def test_a_check_the_settings_do_not_ask_for_saves_nothing(
    session: Any, settings: dict[str, Any]
) -> None:
    """Saving is the user's own business then."""
    session.settings = settings

    assert session.drc_findings() == []
    assert session.backend.saves == 0


@pytest.mark.parametrize(
    "step, reason",
    [("save", "saving the board failed: read-only"), ("run_drc", "read-only")],
)
def test_a_check_that_could_not_run_is_a_red_finding(
    session: Any, monkeypatch: pytest.MonkeyPatch, step: str, reason: str
) -> None:
    """The user decides whether to generate without it."""

    def fail(*_args: object) -> None:
        raise OSError("read-only")

    monkeypatch.setattr(session.backend, step, fail)

    (finding,) = session.drc_findings()

    assert finding.severity.name == "ERROR"
    assert finding.title == f"DRC couldn't run: {reason}"


def test_another_board_is_neither_saved_nor_checked(
    app: SimpleNamespace, session: Any
) -> None:
    """It is not the one the files are made from."""
    session.check_board()
    session.backend.board = app.fake.board_info(token="another-board")

    with pytest.raises(app.api.BoardChanged):
        session.drc_findings()
    assert session.backend.saves == 0

"""A session for the schematic exporter, which needs only a little of one."""

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, Optional


def export_session(
    board_file: object,
    *,
    version: str = "10.0",
    project_name: Optional[str] = None,  # noqa: UP045
    read_board: Callable[[], Any] = lambda: None,
    check_board: Callable[[], None] = lambda: None,
) -> SimpleNamespace:
    """Return a session with a board open from ``board_file`` in KiCad ``version``.

    Like the real one, ``read_board`` checks the board itself.
    """
    return SimpleNamespace(
        check_board=check_board,
        read_board=read_board,
        backend=SimpleNamespace(
            capabilities=SimpleNamespace(kicad_version=version),
            info=lambda: SimpleNamespace(file_name=str(board_file)),
            project_name=lambda: project_name,
        ),
    )

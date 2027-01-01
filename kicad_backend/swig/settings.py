"""Ask KiCad's settings manager for its folder and the board's project."""

import logging
from pathlib import Path
from typing import Any, Optional

_LOGGER = logging.getLogger(__name__)


def settings_dir(pcbnew: Any) -> str:
    """Return KiCad's user settings folder, or "" when KiCad gives none."""
    try:
        folder = pcbnew.SETTINGS_MANAGER.GetUserSettingsPath()
    except Exception as error:
        _LOGGER.warning("KiCad did not give its settings folder: %s", error)
        return ""
    return folder if isinstance(folder, str) else ""


def project_name(pcbnew: Any, board: Any) -> Optional[str]:  # noqa: UP045
    """Return the name of the project KiCad has loaded for the board, if it is known.

    SWIG gives a board's project only as an opaque handle, so it is compared
    with the one the settings manager holds for each project file in the
    board's folder.
    """
    project = board.GetProject()
    if project is None:
        return None
    manager = pcbnew.GetSettingsManager()
    names = [
        path.stem
        for path in Path(str(board.GetFileName())).parent.glob("*.kicad_pro")
        if manager.GetProject(str(path)) == project
    ]
    return names[0] if len(names) == 1 else None

"""Find KiCad's own settings on disk."""

import logging
from typing import Any

_LOGGER = logging.getLogger(__name__)


def settings_dir(pcbnew: Any) -> str:
    """Return KiCad's user settings folder, or "" when KiCad gives none."""
    try:
        folder = pcbnew.SETTINGS_MANAGER.GetUserSettingsPath()
    except Exception as error:
        _LOGGER.warning("KiCad did not give its settings folder: %s", error)
        return ""
    return folder if isinstance(folder, str) else ""

"""KiCad's design rule check, which the settings can force before Generate."""

import logging
import os
from typing import TYPE_CHECKING

from ..generation_review import Finding, drc_failed_finding, drc_findings
from ..kicad_drc import error_violations

if TYPE_CHECKING:
    from .session import PluginSession

logger = logging.getLogger(__name__)


def forced_drc(session: "PluginSession") -> list[Finding]:
    """Save the board and check it, if the settings force that; return what it found.

    KiCad checks the board as it is open, and the board is saved first so that
    its file holds what was checked. A check that can't run is a finding too:
    the user decides whether to generate without it.
    """
    if not session.settings.get("gerber", {}).get("force_drc", False):
        return []
    session.check_board()
    backend = session.backend
    try:
        backend.save()
    except Exception as error:
        return [drc_failed_finding(f"saving the board failed: {error}")]
    try:
        folder = os.path.dirname(backend.info().file_name)
        count, messages = error_violations(backend.run_drc, folder)
    except Exception as error:
        logger.exception("Unexpected error while running forced DRC")
        return [drc_failed_finding(str(error))]
    return drc_findings(count, messages)

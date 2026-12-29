"""The JLC footprint check of the open board, for as long as its setting is on.

``Footprints`` keeps one ``FootprintCheck`` on the board. It starts with the
first ``refresh`` that finds the setting on, and ends with the first that finds
it off, or with ``stop``. Each refresh gives it the board as just read; the
answers it still waits for arrive on its own thread and reach the view through
``Notifier.footprints_checked``.

Generate asks in three calls: ``gather`` asks again for what is missing,
``waiting`` says what has not arrived, and ``judge`` says so of the board the
CPL is made from, with the verdicts on it. A board with variants is never
checked: nothing calls these for it.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Optional

from ..board_parts import is_listed, is_placed
from ..jlcfootprint.cache import FILENAME, Cache
from ..jlcfootprint.controller import CheckedPart, FootprintCheck, Waiting, reason
from ..jlcfootprint.kicad_adapter import BoardPart, board_part
from ..jlcfootprint.verdicts import VerdictStore
from ..jlcfootprint.worker import Buckets

if TYPE_CHECKING:
    from ..kicad_backend import BoardSnapshot
    from .session import PluginSession

logger = logging.getLogger(__name__)

# One pace for the requests of every check this KiCad runs, however often the
# setting is switched or the plugin is opened again.
_BUCKETS = Buckets.default()

_CANNOT_RUN = (
    "The JLC footprint check can't run: {}. If its cache is damaged, delete {} and "
    "the footprints are fetched again. To place the parts by your correction rules "
    "instead, turn off 'Use JLC footprint data for rotations' in Settings."
)


class Footprints:
    """The footprint check of one session."""

    def __init__(self, session: PluginSession) -> None:
        self.session = session
        self.check: Optional[FootprintCheck] = None
        self.problem = ""  # why the check can't run, "" while nothing stops it
        self._files: tuple[str, str] = ("", "")
        # The part each reference finds: its first footprint, as the list shows it.
        self._rows: dict[str, BoardPart] = {}
        self._placed: list[BoardPart] = []

    @property
    def wanted(self) -> bool:
        """Return whether the user turned the check on."""
        return bool(self.session.settings.get("jlcfootprint", {}).get("enabled", False))

    @property
    def running(self) -> bool:
        """Return whether a check follows the board."""
        return self.check is not None

    # The parts list

    def refresh(self, board: BoardSnapshot) -> bool:
        """Follow the setting and the board as just read; return whether the check is on.

        What keeps the check from running is logged once, and the next refresh
        tries again with a new check.
        """
        if not self.wanted:
            self.stop()
            return False
        try:
            self._follow(board)
        except Exception as error:
            # The parts list has to come up whatever the check trips over: its two
            # files, no thread to be had, or a cache that holds damaged data.
            known = self.problem
            self._fail(error)
            if self.problem != known:
                logger.warning("The JLC footprint check can't run: %s", self.problem)
                logger.debug("jlcfootprint: what stopped the check", exc_info=error)
        return True

    def text(self, reference: str) -> Optional[str]:
        """Return the turn of a listed part for its row, None where its rule decides."""
        if self.problem:
            return "Unresolved"
        part = self._rows.get(reference)
        if self.check is None or part is None:
            return None
        return self.check.checked(part).text

    def stop(self) -> None:
        """End the check, if it runs; the view hears no more of it."""
        if self.check is not None:
            self.check.stop()
            self.check = None
        self.problem = ""

    def _fail(self, error: Exception) -> None:
        """End a check that can't go on; only a new one makes a deleted file again."""
        self.stop()
        self.problem = reason(error)

    def _cache_file(self) -> str:
        """Return where the footprints of every project are kept."""
        return os.path.join(self.session.catalog.data_folder(), FILENAME)

    def _follow(
        self, board: BoardSnapshot, *, retry: bool = False
    ) -> dict[str, BoardPart]:
        """Give the check the board's parts, starting it if it doesn't run on these files.

        Return the parts by their footprint's key.
        """
        listed = [
            component
            for component in board.components
            if is_listed(component.reference)
        ]
        parts = {component.key: board_part(component) for component in listed}
        self._rows = {}
        for part in parts.values():
            self._rows.setdefault(part.reference, part)
        self._placed = [
            parts[component.key] for component in listed if is_placed(component)
        ]
        files = (self._cache_file(), self.session.store.dbfile)
        if self.check is not None and (
            files != self._files
            # One that gave up on EasyEDA asks for nothing more; a new one does.
            or (retry and self.check.worker.tripped)
        ):
            self.stop()
        if self.check is None:
            check = FootprintCheck(
                Cache(files[0]),
                VerdictStore(files[1]),
                self.session.notifier.footprints_checked,
                buckets=_BUCKETS,
            )
            check.start()
            self.check, self._files = check, files
        self.check.refresh(parts.values(), retry=retry)
        self.problem = ""
        return parts

    # Generate

    def gather(self) -> None:
        """Take the board as it is now, and ask EasyEDA again for what it failed to give.

        The view hears of every part, since some can be judged at once now. Raise
        RuntimeError when the check can't run.
        """
        self._require(self.session.read_board(), retry=True)
        self.session.notifier.footprints_checked(tuple(self._rows))

    def waiting(self) -> Waiting:
        """Return which parts the CPL places still wait for JLC's footprint.

        Raise RuntimeError when the check has ended since ``gather``: a view that
        reads the board again meanwhile can find that it can't go on.
        """
        if self.problem:
            raise RuntimeError(_CANNOT_RUN.format(self.problem, self._cache_file()))
        if self.check is None:
            raise RuntimeError("The JLC footprint check ended during generation")
        return self.check.waits(self._placed)

    def judge(self, board: BoardSnapshot) -> tuple[dict[str, CheckedPart], Waiting]:
        """Return the verdict on each listed footprint of a board, by its key.

        With them comes which parts the CPL places were still waiting just
        before: an answer that arrives in between can then hold a run up, but
        never let a part through without its verdict. Raise RuntimeError when
        the check can't run.
        """
        parts = self._require(board)
        waiting = self.waiting()
        return {key: self.check.checked(part) for key, part in parts.items()}, waiting

    def _require(
        self, board: BoardSnapshot, *, retry: bool = False
    ) -> dict[str, BoardPart]:
        """Follow the board, or say how to generate without the check."""
        try:
            return self._follow(board, retry=retry)
        except Exception as error:
            self._fail(error)
            raise RuntimeError(
                _CANNOT_RUN.format(self.problem, self._cache_file())
            ) from error

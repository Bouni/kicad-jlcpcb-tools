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

``set_override`` keeps the turn the user wants for a part. ``refetch``,
``recheck``, ``refetch_board`` and ``clear_cache`` have parts looked at once
more. The view hears through the notifier which rows to show again.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import os
from typing import TYPE_CHECKING, Any, Callable, Optional

from ..board_parts import is_listed, is_placed, part_facts
from ..correction_data import AnyCorrection, match_correction
from ..jlcfootprint.cache import FILENAME, Cache, clear_file
from ..jlcfootprint.controller import CheckedPart, FootprintCheck, Waiting, reason
from ..jlcfootprint.detail import PartDetail
from ..jlcfootprint.kicad_adapter import BoardPart, board_part, local_point
from ..jlcfootprint.presentation import BLANK, NO_DATA, Sign, sign_of
from ..jlcfootprint.report import CplPlacement, Rule, some_of
from ..jlcfootprint.verdicts import VerdictStore
from ..jlcfootprint.worker import Buckets, describe_seconds, estimate_seconds
from ..placements import placement_angle, placement_centre
from .assignments import Outcome
from .notify import Message

if TYPE_CHECKING:
    from ..kicad_backend import BoardSnapshot
    from .session import PluginSession

logger = logging.getLogger(__name__)

# One pace for the requests of every check this KiCad runs, however often the
# setting is switched or the plugin is opened again.
_BUCKETS = Buckets.default()

_CANNOT_RUN = (
    "The JLC footprint check can't run: {}. If its cache is damaged, 'Clear cache' in "
    "the right-click menu deletes it and has the footprints fetched again; the file is "
    "{}. To place the parts by your correction rules instead, turn off 'Use JLC "
    "footprint data for rotations' in Settings."
)


class Footprints:
    """The footprint check of one session."""

    def __init__(self, session: PluginSession) -> None:
        self.session = session
        self.check: Optional[FootprintCheck] = None
        self.problem = ""  # why the check can't run, "" while nothing stops it
        self._files: tuple[str, str] = ("", "")
        self._listed: dict[str, BoardPart] = {}  # the list's parts, by their keys
        self._placed: list[BoardPart] = []
        self._lcscs: tuple[str, ...] = ()  # the part numbers on the board, each once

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
        before = (self.check, self.problem)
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
        if before not in ((None, ""), (self.check, self.problem)):
            # The view can have read the board for a few of its rows only.
            self.session.notifier.footprints_checked(tuple(self._listed))
        return True

    def text(self, key: str) -> Optional[str]:
        """Return the turn of a listed footprint for its row, None where its rule decides."""
        if self.problem:
            return "Unresolved"
        part = self._listed.get(key)
        if self.check is None or part is None:
            return None
        return self.check.checked(part).text

    def sign(
        self,
        part: Mapping[str, Any],
        corrections: Optional[Sequence[AnyCorrection]],
    ) -> Sign:
        """Return the sign of a listed part for its row, and the text that explains it.

        ``part`` is the row, as ``part_facts`` gives it. ``corrections`` are the
        rules the CPL is made with, None while they can't be read.
        """
        if self.problem and part["lcsc"]:
            return NO_DATA._replace(help=self._cannot_run())
        found = self._listed.get(part["key"])
        if self.check is None or found is None:
            return BLANK
        checked = self.check.checked(found)
        return sign_of(
            self._placement(checked, part, corrections or ()),
            checked.package,
            corrections is not None,
        )

    def detail(
        self, key: str, corrections: Optional[Sequence[AnyCorrection]]
    ) -> Optional[PartDetail]:
        """Return all that is known of a listed part, None for one not checked.

        ``corrections`` are as for ``sign``.
        """
        found = self._listed.get(key)
        if self.check is None or found is None or not found.lcsc:
            return None
        components = self.session.board.components
        component = next((each for each in components if each.key == key), None)
        if component is None:
            return None
        checked = self.check.checked(found)
        return PartDetail(
            found,
            self._placement(checked, part_facts(component), corrections or ()),
            placement_angle(component),
            local_point(placement_centre(component), component),
            is_placed(component),
            self.check.sharing(found),
            corrections is not None,
            self.check.compare(found),
        )

    def _placement(
        self,
        checked: CheckedPart,
        part: Mapping[str, Any],
        corrections: Sequence[AnyCorrection],
    ) -> CplPlacement:
        """Return how the CPL places a listed part under these rules."""
        exact = self.session.settings.get("jlcfootprint", {}).get("exact_origin", False)
        match = match_correction(
            corrections,
            part["reference"],
            part["value"],
            part["footprint"],
            part["lcsc"],
        )
        return CplPlacement.of(
            checked, bool(exact) and checked.origin is not None, Rule.of(match)
        )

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

    def _cannot_run(self) -> str:
        """Say what keeps the check from running, and the ways out."""
        return _CANNOT_RUN.format(self.problem, self._cache_file())

    def _cache_file(self) -> str:
        """Return where the footprints of every project are kept."""
        return os.path.join(self.session.catalog.data_folder(), FILENAME)

    def _verdict_file(self) -> str:
        """Return the project's file, which the view can have dropped."""
        if self.session.store is None:
            raise RuntimeError("the project's part storage is unavailable")
        return self.session.store.dbfile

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
        self._listed = parts
        self._placed = [
            parts[component.key] for component in listed if is_placed(component)
        ]
        self._lcscs = tuple(
            dict.fromkeys(part.lcsc for part in parts.values() if part.lcsc)
        )
        files = (self._cache_file(), self._verdict_file())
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

    # What the user decides

    def set_override(
        self, part: BoardPart, rotation: Optional[int], note: str = ""
    ) -> Outcome:
        """Turn a part as the user says, whatever its footprint; None undoes it.

        It holds for every part with the number on the same pads, and is kept in
        the project. ``part`` is the one the user was shown: when the board has it
        with another number or other pads by now, nothing is set.
        """
        try:
            self.refresh(self.session.read_board())
            if self.check is None:
                raise RuntimeError(self.problem or "the footprint check is off")
            now = self._listed.get(part.key)
            if now is None or now.kept_under != part.kept_under:
                self.session.notifier.footprints_checked((part.key,))
                raise RuntimeError("it has changed on the board since it was shown")
            self.check.set_override(part, rotation, note)
        except Exception as error:
            self.session.report(
                error,
                f"Unable to set the rotation of {part.reference}: {reason(error)}",
            )
            return Outcome(False)
        turned = self.check.sharing(part)
        self.session.notifier.footprints_checked(tuple(each.key for each in turned))
        names = tuple(dict.fromkeys(each.reference for each in turned))
        done = (
            "the rotation you set is removed"
            if rotation is None
            else f"turned {rotation}° from now on, as you set it"
        )
        return Outcome(
            messages=(Message.info(f"{part.lcsc} on {some_of(names)}: {done}."),)
        )

    def refetch(self, keys: Sequence[str]) -> Outcome:
        """Fetch JLC's footprints of the listed parts with these keys again."""

        def fetch(board: BoardSnapshot) -> str:
            self._follow(board, retry=True)
            parts = [self._listed[key] for key in keys if key in self._listed]
            self.check.fetch_again(
                dict.fromkeys(part.lcsc for part in parts if part.lcsc)
            )
            return ""

        return self._look_again("fetch JLC's footprints", fetch)

    def recheck(self) -> Outcome:
        """Judge the whole board again from what is at hand, asking for what is not."""

        def judge(board: BoardSnapshot) -> str:
            # What the user wanted anew and has not come yet is still wanted.
            anew = () if self.check is None else tuple(self.check.anew)
            self.stop()
            self._follow(board)
            self.check.fetch_again(anew)
            return "Every part is checked against JLC's footprint again."

        return self._look_again("check the board again", judge)

    def refetch_board(self) -> Outcome:
        """Fetch JLC's footprint of every part on the board again."""

        def fetch(board: BoardSnapshot) -> str:
            self._follow(board, retry=True)
            self.check.fetch_again(self._lcscs)
            return ""

        return self._look_again("fetch JLC's footprints", fetch)

    def clear_cache(self) -> Outcome:
        """Delete the footprints kept for every project, and fetch this board's again."""

        def clear(board: BoardSnapshot) -> str:
            self._verdict_file()  # without one, nothing would be fetched after this
            self.stop()
            clear_file(self._cache_file())
            self._follow(board)
            return "The JLC footprints kept for all projects are deleted."

        return self._look_again("clear the footprint cache", clear)

    @property
    def board_estimate(self) -> str:
        """Say how much ``refetch_board`` and ``clear_cache`` ask EasyEDA for."""
        count = len(self._lcscs)
        time_left = describe_seconds(estimate_seconds(count, 0))
        return f"{count} part number{'' if count == 1 else 's'}, about {time_left}"

    def _look_again(self, action: str, step: Callable[[BoardSnapshot], str]) -> Outcome:
        """Run ``step`` on the board as it is now; it returns the line for the log, if any.

        The view hears of every part, since some can be judged at once.
        """
        board = self.session.read_for(action)
        if board is None:
            return Outcome(False)
        try:
            text = step(board)
        except Exception as error:
            self._fail(error)
            outcome = Outcome(False, messages=(Message.warning(self._cannot_run()),))
        else:
            outcome = Outcome(messages=(Message.info(text),) if text else ())
        self.session.notifier.footprints_checked(tuple(self._listed))
        return outcome

    # Generate

    def gather(self) -> None:
        """Take the board as it is now, and ask EasyEDA again for what it failed to give.

        Raise RuntimeError when the check can't run.
        """
        self._require(self.session.read_board(), retry=True)

    def waiting(self) -> Waiting:
        """Return which parts the CPL places still wait for JLC's footprint.

        Raise RuntimeError when the check has ended since ``gather``: a view that
        reads the board again meanwhile can find that it can't go on.
        """
        if self.problem:
            raise RuntimeError(self._cannot_run())
        if self.check is None:
            raise RuntimeError("The JLC footprint check ended during generation")
        return self.check.waits(self._placed)

    def judge(self, board: BoardSnapshot) -> tuple[dict[str, CheckedPart], Waiting]:
        """Return the verdict on each listed footprint of a board, by its key.

        With them comes which of the parts the CPL places were still waiting at
        that moment. Raise RuntimeError when the check can't run.
        """
        parts = self._require(board)
        return self.check.judged(parts, self._placed)

    def _require(
        self, board: BoardSnapshot, *, retry: bool = False
    ) -> dict[str, BoardPart]:
        """Follow the board, or say how to generate without the check.

        The view hears of every part: some can be judged at once now, or none can
        any more.
        """
        try:
            return self._follow(board, retry=retry)
        except Exception as error:
            self._fail(error)
            raise RuntimeError(self._cannot_run()) from error
        finally:
            self.session.notifier.footprints_checked(tuple(self._listed))

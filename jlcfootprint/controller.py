"""The footprint check of one open board: ask EasyEDA, judge each part, remember.

:meth:`FootprintCheck.refresh` takes the board's parts on the caller's thread.
What the cache already holds is judged there and then; the rest is queued for the
fetch worker: a batch lookup for a part number the cache does not know, then the
footprint and symbol documents its row still lacks.  The answers arrive on the
worker's thread, go into the cache, and once a part number's row is complete every
footprint on the board that carries it is judged.

The work is done per :class:`Target`, a part number on one footprint, so a hundred
equal resistors are judged once.  Every target is judged from the cache once per
session rather than taken from the project's store: that costs well under a
millisecond, and an updated resolver, a renamed footprint or an edited courtyard is
always picked up.  The store keeps the last verdict and the user's override.

One lock keeps each step of a refresh and each answer whole with respect to the
other.  Stdlib only; the board comes in as :class:`BoardPart` and changes go out
through one callback.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
import logging
import math
import sqlite3
import threading
import time
from typing import Any, NamedTuple, Optional

from .cache import Cache
from .drawing import drawing_marks
from .easyeda_client import FOOTPRINT, SYMBOL, EasyEdaClient
from .easyeda_parse import ComponentRecord
from .geometry import Pad, easyeda_pads_to_mm
from .kicad_adapter import BoardPart
from .records import DrawingMarks
from .resolver import Verdict
from .resolving import resolve_record
from .verdicts import FAILED, PENDING, StoredVerdict, VerdictStore
from .worker import LOOKUP, Buckets, FetchWorker, describe_seconds, estimate_seconds

logger = logging.getLogger(__name__)

# How long the fetch thread leaves the lock alone between two parts of an answer.
LET_GO_S = 0.0001

# Why a part has no data once the worker asks EasyEDA for nothing more.
GAVE_UP = "EasyEDA did not answer, so the check stopped asking"


class Target(NamedTuple):
    """What one verdict is about: a part number on one footprint, as the resolver reads it.

    The name is part of it because it can say what the pads do not: KiCad's
    ``L_0402`` and ``LED_0402`` share their pads, and only one is polarized.
    """

    lcsc: str
    footprint_hash: str
    footprint_name: str
    courtyard: Optional[tuple[float, float, float, float]]

    @classmethod
    def of(cls, part: BoardPart) -> Target:
        """Return the target a board part shares with every part like it."""
        return cls(part.lcsc, part.footprint_hash, part.footprint_name, part.courtyard)


@dataclass(frozen=True)
class CheckedPart:
    """One board part with the check's verdict on it, None for one without an LCSC number."""

    part: BoardPart
    verdict: Optional[StoredVerdict] = None
    package: str = ""  # the name of JLC's footprint, "" while it is not known

    @property
    def rotation(self) -> Optional[int]:
        """Return the turn the check gives the part, None to leave it to the rules."""
        return None if self.verdict is None else self.verdict.emitted_rotation

    @property
    def origin(self) -> Optional[tuple[float, float]]:
        """Return JLC's package origin in the footprint's frame (mm), None without one."""
        return None if self.verdict is None else self.verdict.origin

    @property
    def text(self) -> Optional[str]:
        """Return the turn as the parts list shows it, None to leave it to the rules."""
        return None if self.verdict is None else self.verdict.display_text


class Comparison(NamedTuple):
    """What EasyEDA has on a part, and the part compared with it once more.

    ``solved`` has what is not kept of a verdict, such as how the pads lie on JLC's.
    """

    record: Optional[ComponentRecord] = None  # None until EasyEDA has answered
    fetched_at: int = 0  # when its footprint was, or the part if it has none
    pads: tuple[Pad, ...] = ()  # JLC's, in mm
    marks: Optional[DrawingMarks] = None
    solved: Optional[Verdict] = None
    problem: str = ""  # why the cache can't be read


@dataclass(frozen=True)
class Waiting:
    """The references that still wait, and roughly how long all the requests left take."""

    references: tuple[str, ...]
    seconds: float


def _targets(parts: Iterable[BoardPart]) -> dict[Target, BoardPart]:
    """Return the parts' targets, each with one of the parts that share it."""
    return {Target.of(part): part for part in parts if part.lcsc}


class FootprintCheck:
    """Judge one open board's parts against JLC's footprints, fetching what is missing.

    ``on_change`` is called with the keys of the footprints whose data arrived or
    whose fetch failed.  It runs on the worker's thread with the check's lock
    held, so it must only hand them over; it is never called once :meth:`stop`
    has returned.
    Checks that follow one another in a session share ``buckets``, which keeps the
    pace of the requests across them.
    """

    def __init__(
        self,
        cache: Cache,
        verdicts: VerdictStore,
        on_change: Callable[[tuple[str, ...]], None],
        *,
        client: Optional[EasyEdaClient] = None,
        buckets: Optional[Buckets] = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.cache = cache
        self.verdicts = verdicts
        self.on_change = on_change
        self.client = client or EasyEdaClient()
        self.now = now
        self.lock = threading.RLock()
        self.stopped = False
        self.parts: tuple[BoardPart, ...] = ()
        # Every target seen in this session: its verdict, or that it waits for its
        # data (PENDING) or could not get it (FAILED), the override kept with each.
        self.states: dict[Target, StoredVerdict] = {}
        # The name of each part number's JLC footprint, once it has been judged.
        self.packages: dict[str, str] = {}
        # The requests each part number still waits for: (LOOKUP, its number) or
        # (FOOTPRINT or SYMBOL, uuid).
        self.waiting: dict[str, set[tuple[str, str]]] = {}
        # Those whose drawings are all fetched, though the cache may have them.  One
        # that got no verdict stays here, so a retry asks for all of them as well.
        self.anew: set[str] = set()
        # The waiting ones that a request has failed for.  Asking again starts them over.
        self.failed: set[str] = set()
        self.worker = FetchWorker(
            self._lookup,
            self._fetch,
            self._on_lookup,
            self._on_document,
            self._on_tripped,
            buckets=buckets,
        )
        # Every request, retries included, spends the worker's tokens, and a stop
        # cuts a backoff short.
        self.client.acquire = self.worker.acquire
        self.client.wait = self.worker.wait_for

    def start(self) -> None:
        """Start the fetch thread."""
        self.worker.start()

    def stop(self) -> None:
        """End the check without waiting for a request in flight, whose answer is dropped."""
        with self.lock:
            self.stopped = True
        self.worker.stop(timeout=0)

    # ------------------------------------------------------------------
    # The board
    # ------------------------------------------------------------------

    def refresh(self, parts: Iterable[BoardPart], *, retry: bool = False) -> None:
        """Take the board's parts as they are now; judge the new ones, or ask for their data.

        ``retry`` asks again for the parts whose fetch failed, which are otherwise
        left alone for the session.  Raises whatever a cache or project's store that
        cannot be used or read raises; the parts not reached are taken up by the
        next refresh.
        """
        again = (PENDING, FAILED) if retry else (PENDING,)
        parts = tuple(parts)
        targets = _targets(parts)
        with self.lock:
            # Read before the parts are taken over: when the store fails here, each
            # part the check has still has a state, which an answer counts on.
            new = {
                target: self._pending(target)
                for target in targets
                if target not in self.states
            }
            self.parts = parts
            self.states.update(new)
            unjudged: dict[str, None] = {}  # part numbers, each once, in board order
            for target in targets:
                state = self.states[target]
                if state.status not in again:
                    continue
                self.states[target] = replace(state, status=PENDING, notes=None)
                unjudged[target.lcsc] = None
            self._settle(unjudged)

    def fetch_again(self, lcscs: Collection[str]) -> None:
        """Ask EasyEDA once more about these part numbers, whatever the cache has on them.

        Only a drawing that can be read replaces one the cache has; without one the
        part is judged by its old data again, unless EasyEDA names another drawing
        for it now.  A new footprint counts for every part number that has it, asked
        for or not, and even when its pads can't be read.
        """
        with self.lock:
            for target, state in self.states.items():
                if target.lcsc in lcscs:
                    self.states[target] = _unjudged(state)
            self._settle(lcscs, anew=True)

    def checked(self, part: BoardPart) -> CheckedPart:
        """Return a part with its verdict; one no refresh has seen is pending."""
        if not part.lcsc:
            return CheckedPart(part)
        target = Target.of(part)
        with self.lock:
            state = self.states.get(target)
            package = self.packages.get(part.lcsc, "")
        return CheckedPart(part, state or StoredVerdict(*target[:3]), package)

    def compare(self, part: BoardPart) -> Comparison:
        """Compare a part with what the cache has on it now, for a closer look at it."""
        try:
            cached = self.cache.part(part.lcsc)
        except Exception as problem:
            logger.debug("jlcfootprint: the cache can't be read", exc_info=True)
            return Comparison(problem=reason(problem))
        if cached is None:
            return Comparison()
        record = cached.record
        known = Comparison(record, cached.footprint_fetched_at or cached.fetched_at)
        try:
            return known._replace(
                # One without a place or a size can't be drawn, and gets no turn.
                pads=tuple(
                    pad
                    for pad in easyeda_pads_to_mm(record.pads)
                    if math.isfinite(
                        pad.x + pad.y + pad.width + pad.height + pad.rotation
                    )
                ),
                marks=drawing_marks(
                    record.symbol_shapes,
                    record.footprint_shapes,
                    record.footprint_origin,
                ),
                solved=resolve_record(
                    part.pads, part.footprint_name, record, part.courtyard
                ),
            )
        except Exception:
            # Its verdict says so already: judging it has failed on the same data.
            logger.debug(
                "jlcfootprint: comparing %s failed", part.reference, exc_info=True
            )
            return known

    def waits(self, parts: Iterable[BoardPart]) -> Waiting:
        """Return which of these parts wait for their data, and how long all of it takes.

        A part with an override does not count: it goes out as the user set it.
        Nothing is waited for once the worker has given up on EasyEDA.  A reference
        a panel repeats is named once.
        """
        checked = (self.checked(part) for part in parts)
        references = (
            ()
            if self.worker.tripped
            else tuple(
                dict.fromkeys(
                    each.part.reference
                    for each in checked
                    if each.verdict is not None
                    and each.verdict.status == PENDING
                    and each.verdict.source != "override"
                )
            )
        )
        with self.lock:
            # What the parts wait for, and not what is queued: a lookup in flight
            # is still followed by the documents of each of its parts.
            requests = set().union(*self.waiting.values())
        lookups = sum(kind == LOOKUP for kind, _key in requests)
        _jobs, backoff = self.worker.active()
        return Waiting(
            references, estimate_seconds(lookups, len(requests) - lookups) + backoff
        )

    def judged(
        self, parts: Mapping[str, BoardPart], placed: Iterable[BoardPart]
    ) -> tuple[dict[str, CheckedPart], Waiting]:
        """Return these parts with their verdicts, and which of the placed ones wait.

        Both are of one moment: an answer that arrives meanwhile is in neither, so
        two copies of a part never get different verdicts.
        """
        with self.lock:
            waiting = self.waits(placed)
            return {key: self.checked(part) for key, part in parts.items()}, waiting

    def _pending(self, target: Target) -> StoredVerdict:
        """Return the state of a target still to be judged, with the user's override on it."""
        stored = self.verdicts.get(target.lcsc, target.footprint_hash)
        pending = _unjudged(stored or StoredVerdict(*target[:3]))
        # The name the target has now, which may not be the one it was judged under.
        return replace(pending, footprint_name=target.footprint_name)

    # ------------------------------------------------------------------
    # The user's own turn
    # ------------------------------------------------------------------

    def set_override(
        self, part: BoardPart, rotation: Optional[int], note: str = ""
    ) -> None:
        """Turn a part, and each that shares its verdict, as the user says; None undoes it."""
        with self.lock:
            self.verdicts.set_override(
                *part.kept_under, rotation, note, footprint_name=part.footprint_name
            )
            for target, state in self.states.items():
                if target[:2] == part.kept_under:
                    self.states[target] = replace(
                        state,
                        override_rotation=rotation,
                        override_note=None if rotation is None else note or None,
                    )

    def sharing(self, part: BoardPart) -> tuple[BoardPart, ...]:
        """Return the board's parts that an override of this part turns."""
        return tuple(
            other for other in self.parts if other.kept_under == part.kept_under
        )

    # ------------------------------------------------------------------
    # Judging and asking, with the lock held
    # ------------------------------------------------------------------

    def _settle(self, lcscs: Collection[str], *, anew: bool = False) -> None:
        """Judge these part numbers from the cache, or ask for what it lacks.

        ``anew`` asks for all of their data, whatever the cache has.
        """
        asked = 0
        for lcsc in lcscs:
            if self._is_asked_for(lcsc, anew):
                continue
            if anew:
                self._look_up(lcsc)
                asked += 1
            else:
                asked += not self._judge_or_ask(lcsc)
        if anew:
            self.anew.update(lcscs)
            self.failed.difference_update(lcscs)
        if self.worker.tripped:
            # It takes no more requests, so nothing would ever answer these.
            self._give_up([lcsc for lcsc in lcscs if lcsc in self.waiting], GAVE_UP)
        elif asked:
            logger.info(
                "JLC footprint check: asking EasyEDA about %d part number(s), about %s",
                asked,
                describe_seconds(self.worker.estimate_seconds()),
            )

    def _is_asked_for(self, lcsc: str, anew: bool) -> bool:
        """Return whether what a part number needs is on its way, all of it if ``anew``."""
        requests = self.waiting.get(lcsc)
        if requests is None:
            return False
        # What follows an answered lookup is only what the cache lacked.
        whole = lcsc in self.anew and lcsc not in self.failed
        return not anew or whole or (LOOKUP, lcsc) in requests

    def _judge_or_ask(self, lcsc: str) -> bool:
        """Judge a part number from the cache, or queue what it still needs; say whether it was judged."""
        needed = self.cache.needs(lcsc, self.now())
        if lcsc in self.anew:
            needed = {"lookup"}
        if not needed:
            self._judge(lcsc)
            return True
        if "lookup" in needed:
            self._look_up(lcsc)
        else:
            self._ask_for_documents(lcsc, needed)
        return False

    def _look_up(self, lcsc: str) -> None:
        """Queue the lookup of a part number."""
        self.waiting[lcsc] = {(LOOKUP, lcsc)}
        self.worker.enqueue_lookups([lcsc])

    def _ask_for_documents(self, lcsc: str, needed: set[str]) -> None:
        """Queue the documents a part number needs once it has been looked up."""
        record = self.cache.part(lcsc).record
        uuids = {FOOTPRINT: record.puuid, SYMBOL: record.symbol_uuid}
        requests = {(kind, uuids[kind]) for kind in needed}
        self.waiting[lcsc] = requests
        self.worker.enqueue_documents(requests)

    def _judge(self, lcsc: str) -> None:
        """Judge every target on the board with this part number that has no verdict yet."""
        record = self.cache.part(lcsc).record
        self.packages[lcsc] = record.package_name
        for target, part in _targets(self.parts).items():
            if target.lcsc != lcsc or self.states[target].status not in (
                PENDING,
                FAILED,
            ):
                continue
            try:
                verdict = resolve_record(
                    part.pads, part.footprint_name, record, part.courtyard
                )
            except Exception as error:
                # The data comes from outside: what one part's trips over must not
                # stop the others, and the part itself must not pass unnoticed.  It
                # is not FAILED, as a retry would judge the same data from the cache.
                logger.exception("jlcfootprint: judging %s failed", part.reference)
                self.states[target] = replace(
                    self.states[target],
                    status="unknown",
                    puuid=record.puuid,
                    notes=f"the check failed on its data ({reason(error)})",
                )
                continue
            self.states[target] = self.verdicts.save(
                lcsc,
                target.footprint_hash,
                target.footprint_name,
                record.puuid,
                verdict,
                self.now(),
            )

    def _give_up(self, lcscs: Collection[str], error: str) -> None:
        """Stop waiting for these part numbers' data and record why; overrides stay.

        A part that was fetched again and still has its old data is judged by that.
        """
        for lcsc in lcscs:
            self.waiting.pop(lcsc, None)
        known = []
        try:
            for lcsc in lcscs:
                if not self.cache.needs(lcsc, self.now()):
                    self.anew.discard(lcsc)
                    self._judge(lcsc)
                    known.append(lcsc)
        except Exception:
            # The cache or the store can be the very thing that has failed, and each
            # part tried could wait for a locked one, so the rest is not tried.
            logger.debug("jlcfootprint: judging by old data failed", exc_info=True)
        lost = [lcsc for lcsc in lcscs if lcsc not in known]
        if known:
            _log_kept(known, error)
        if lost:
            logger.warning(
                "JLC footprint check: no data for %s: %s", ", ".join(lost), error
            )
        for lcsc in lost:
            self.packages.pop(lcsc, None)
        for target, state in list(self.states.items()):
            if target.lcsc in lost and state.status == PENDING:
                self.states[target] = replace(state, status=FAILED, notes=error)

    def _tell(self, lcscs: Iterable[str]) -> None:
        """Report the parts whose part numbers are settled now, judged or failed."""
        settled = set(lcscs)
        if not settled:
            return
        self.on_change(tuple(part.key for part in self.parts if part.lcsc in settled))
        if not self.waiting:
            logger.info("JLC footprint check: no part waits for EasyEDA any more")

    # ------------------------------------------------------------------
    # On the worker's thread
    # ------------------------------------------------------------------

    def _lookup(self, codes: list[str]) -> Any:
        logger.debug("jlcfootprint: looking up %d part(s)", len(codes))
        return self.client.search_by_codes(codes)

    def _fetch(self, kind: str, uuid: str) -> Any:
        logger.debug("jlcfootprint: fetching %s %s", kind, uuid)
        if kind == FOOTPRINT:
            return self.client.fetch_footprint(uuid)
        return self.client.fetch_symbol(uuid)

    def _on_lookup(self, codes: list[str], lookup: Any) -> None:
        """Store each part's uuids and ask for its documents; an unknown part is judged as such."""
        error = _failure(lookup)
        failed = list(codes) if error else []
        settled = []
        # The lock is taken per part, so a refresh waits for one part's writes and
        # not for two hundred.  Without the pause this thread would have it again
        # before one that waits for it wakes up.
        for index, code in enumerate(() if error else codes):
            time.sleep(LET_GO_S)
            with self.lock:
                if self.stopped:
                    return
                try:
                    if self._store_lookup(code, lookup.devices.hits.get(code)):
                        settled.append(code)
                except Exception as problem:
                    # A cache or store that cannot be written fails the rest too.
                    logger.exception("jlcfootprint: storing %s failed", code)
                    error, failed = reason(problem), codes[index:]
                    break
        with self.lock:
            if not self.stopped:
                self._give_up(failed, error)
                self._tell(settled + failed)

    def _store_lookup(self, code: str, hit: Any) -> bool:
        """Store one part's answer; say whether the part could be judged with it."""
        self.waiting.pop(code, None)
        if (hit is None or not hit.puuid) and self.cache.status(code) == "ok":
            _log_kept([code], "EasyEDA names no footprint for the part any more")
        elif hit is None:
            self.cache.store_lookup_miss(code, self.now())
        else:
            self.cache.store_lookup(
                code,
                hit.symbol_uuid,
                hit.puuid,
                self.now(),
                package_name=hit.package_name,
            )
            uuids = {FOOTPRINT: hit.puuid, SYMBOL: hit.symbol_uuid}
            drawings = {kind for kind, uuid in uuids.items() if uuid}
            if code in self.anew and drawings:
                self._ask_for_documents(code, drawings)
                return False
        self.anew.discard(code)
        return self._judge_or_ask(code)

    def _on_document(self, kind: str, uuid: str, document: Any) -> None:
        """Store a footprint or a symbol, and judge each part that has everything now.

        Parts judged by the footprint that a new one replaces are judged again. A
        request that failed is given up on only for the parts without such a drawing
        from before; the others go on to wait for what else they asked for.
        """
        request = (kind, uuid)
        with self.lock:
            if self.stopped:
                return
            waiting = [
                lcsc for lcsc, requests in self.waiting.items() if request in requests
            ]
            error = "" if getattr(document, "unreadable", False) else _failure(document)
            lost: list[str] = []
            recalled: list[str] = []
            try:
                if error:
                    lost = self._lacking(kind, waiting, error)
                    self.failed.update(waiting)
                else:
                    self._store_document(kind, document, waiting)
                    recalled = self._recall(uuid)
                settled = [
                    lcsc
                    for lcsc in waiting
                    if lcsc not in lost and self._take_answer(lcsc, request)
                ]
                for lcsc in recalled:
                    # Another KiCad can have dropped it from the cache.  It
                    # waits then, and its row shows that.
                    self._judge_or_ask(lcsc)
                settled += recalled
            except Exception as problem:
                logger.exception("jlcfootprint: storing %s %s failed", kind, uuid)
                error, lost, settled = reason(problem), waiting + recalled, []
            self._give_up(lost, error)
            self._tell(settled + lost)

    def _recall(self, puuid: str) -> list[str]:
        """Take back the verdicts by a footprint that a new one has replaced.

        Return their part numbers but for those that wait for an answer anyway.
        """
        recalled: dict[str, None] = {}
        for target, state in self.states.items():
            if state.puuid == puuid:
                self.states[target] = _unjudged(state)
                if target.lcsc not in self.waiting:
                    recalled[target.lcsc] = None
        return list(recalled)

    def _store_document(self, kind: str, document: Any, waiting: list[str]) -> None:
        """Store what EasyEDA served, or that it has nothing usable, for the parts waiting on it.

        A part that has the drawing from before keeps it unless the new one can be read.
        A footprint with pads that can't be read replaces it: JLC places that one now.
        """
        record = document.record
        if record.status != "ok":
            waiting = self._lacking(
                kind, waiting, f"EasyEDA served no {kind} that can be used"
            )
        if kind == SYMBOL:
            for lcsc in waiting:
                self.cache.store_symbol(
                    lcsc, record, self.now(), unreadable=document.unreadable
                )
        elif record.status == "ok":
            self.cache.store_footprint(record, self.now())
        else:
            # Without a footprint there is nothing to compare: the part reads as one
            # EasyEDA does not know, which is asked about again after a month.
            for lcsc in waiting:
                self.cache.store_lookup_miss(lcsc, self.now())

    def _lacking(self, kind: str, lcscs: list[str], why: str) -> list[str]:
        """Return those that have no such drawing from before; log that the others keep theirs."""
        lacking = [lcsc for lcsc in lcscs if kind in self.cache.needs(lcsc, self.now())]
        known = [lcsc for lcsc in lcscs if lcsc not in lacking]
        if known:
            _log_kept(known, why)
        return lacking

    def _take_answer(self, lcsc: str, request: tuple[str, str]) -> bool:
        """Take one answer off what a part number waits for; say whether it is settled now."""
        requests = self.waiting[lcsc]
        requests.discard(request)
        missing = self.cache.needs(lcsc, self.now())
        if requests and (missing or lcsc in self.anew):
            return False
        self.anew.discard(lcsc)
        if missing:
            # Every answer is in and something is missing all the same: another
            # KiCad changed the shared cache meanwhile.  Asking on could never end.
            self._give_up([lcsc], "its cached data changed while it was fetched")
        else:
            del self.waiting[lcsc]
            self._judge(lcsc)
        return True

    def _on_tripped(self, _message: str) -> None:
        """Give up on everything still waited for, as the worker has."""
        with self.lock:
            if not self.stopped:
                given_up = list(self.waiting)
                self._give_up(given_up, GAVE_UP)
                self._tell(given_up)


def _unjudged(state: StoredVerdict) -> StoredVerdict:
    """Return a state without its verdict: it waits for one, and keeps the override."""
    return StoredVerdict(
        state.lcsc,
        state.footprint_hash,
        state.footprint_name,
        override_rotation=state.override_rotation,
        override_note=state.override_note,
    )


def _log_kept(lcscs: Iterable[str], why: str) -> None:
    """Log that the old data of these part numbers stays although new data was asked for."""
    logger.warning(
        "JLC footprint check: what was known of %s still counts: %s",
        ", ".join(lcscs),
        why,
    )


def reason(problem: Exception) -> str:
    """Return what an error says, with its kind unless it speaks for itself."""
    said = str(problem)
    if said and isinstance(problem, (sqlite3.Error, OSError, RuntimeError)):
        return said
    return f"{type(problem).__name__}: {said}" if said else type(problem).__name__


def _failure(answer: Any) -> str:
    """Return why a request failed, "" when it was answered."""
    if not (answer.failed or answer.transient):
        return ""
    return str(answer.error or "the request failed")

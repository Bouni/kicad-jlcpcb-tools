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
import sqlite3
import threading
import time
from typing import Any, NamedTuple, Optional

from .cache import Cache
from .easyeda_client import FOOTPRINT, SYMBOL, EasyEdaClient
from .kicad_adapter import BoardPart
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
        # The requests each part number still waits for: (LOOKUP, its number) or
        # (FOOTPRINT or SYMBOL, uuid).
        self.waiting: dict[str, set[tuple[str, str]]] = {}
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

    def checked(self, part: BoardPart) -> CheckedPart:
        """Return a part with its verdict; one no refresh has seen is pending."""
        if not part.lcsc:
            return CheckedPart(part)
        target = Target.of(part)
        with self.lock:
            state = self.states.get(target)
        return CheckedPart(part, state or StoredVerdict(*target[:3]))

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
        pending = StoredVerdict(
            target.lcsc, target.footprint_hash, target.footprint_name
        )
        stored = self.verdicts.get(target.lcsc, target.footprint_hash)
        if stored is None:
            return pending
        return replace(
            pending,
            override_rotation=stored.override_rotation,
            override_note=stored.override_note,
        )

    # ------------------------------------------------------------------
    # The user's own turn
    # ------------------------------------------------------------------

    def set_override(
        self, part: BoardPart, rotation: Optional[int], note: str = ""
    ) -> None:
        """Turn a part, and each that shares its verdict, as the user says; None undoes it."""
        key = (part.lcsc, part.footprint_hash)
        with self.lock:
            self.verdicts.set_override(
                *key, rotation, note, footprint_name=part.footprint_name
            )
            for target, state in self.states.items():
                if target[:2] == key:
                    self.states[target] = replace(
                        state,
                        override_rotation=rotation,
                        override_note=None if rotation is None else note or None,
                    )

    def sharing(self, part: BoardPart) -> tuple[BoardPart, ...]:
        """Return the board's parts that an override of this part turns."""
        key = (part.lcsc, part.footprint_hash)
        return tuple(
            other for other in self.parts if (other.lcsc, other.footprint_hash) == key
        )

    # ------------------------------------------------------------------
    # Judging and asking, with the lock held
    # ------------------------------------------------------------------

    def _settle(self, lcscs: Collection[str]) -> None:
        """Judge these part numbers from the cache, or ask for what it lacks."""
        asked = 0
        for lcsc in lcscs:
            if lcsc not in self.waiting:
                asked += not self._judge_or_ask(lcsc)
        if self.worker.tripped:
            # It takes no more requests, so nothing would ever answer these.
            self._give_up([lcsc for lcsc in lcscs if lcsc in self.waiting], GAVE_UP)
        elif asked:
            logger.info(
                "JLC footprint check: asking EasyEDA about %d part number(s), about %s",
                asked,
                describe_seconds(self.worker.estimate_seconds()),
            )

    def _judge_or_ask(self, lcsc: str) -> bool:
        """Judge a part number from the cache, or queue what it still needs; say whether it was judged."""
        needed = self.cache.needs(lcsc, self.now())
        if not needed:
            self._judge(lcsc)
            return True
        if "lookup" in needed:
            self.waiting[lcsc] = {(LOOKUP, lcsc)}
            self.worker.enqueue_lookups([lcsc])
            return False
        record = self.cache.part(lcsc).record
        uuids = {FOOTPRINT: record.puuid, SYMBOL: record.symbol_uuid}
        requests = {(kind, uuids[kind]) for kind in needed}
        self.waiting[lcsc] = requests
        self.worker.enqueue_documents(requests)
        return False

    def _judge(self, lcsc: str) -> None:
        """Judge every target on the board with this part number that has no verdict yet."""
        record = self.cache.part(lcsc).record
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
        """Stop waiting for these part numbers' data and record why; overrides stay."""
        if not lcscs:
            return
        logger.warning(
            "JLC footprint check: no data for %s: %s", ", ".join(lcscs), error
        )
        for lcsc in lcscs:
            self.waiting.pop(lcsc, None)
        for target, state in list(self.states.items()):
            if target.lcsc in lcscs and state.status == PENDING:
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
        if hit is None:
            self.cache.store_lookup_miss(code, self.now())
        else:
            self.cache.store_lookup(
                code,
                hit.symbol_uuid,
                hit.puuid,
                self.now(),
                package_name=hit.package_name,
            )
        return self._judge_or_ask(code)

    def _on_document(self, kind: str, uuid: str, document: Any) -> None:
        """Store a footprint or a symbol, and judge each part that has everything now."""
        request = (kind, uuid)
        with self.lock:
            if self.stopped:
                return
            waiting = [
                lcsc for lcsc, requests in self.waiting.items() if request in requests
            ]
            error = "" if getattr(document, "unreadable", False) else _failure(document)
            settled = waiting
            if not error:
                try:
                    self._store_document(kind, document, waiting)
                    settled = [
                        lcsc for lcsc in waiting if self._take_answer(lcsc, request)
                    ]
                except Exception as problem:
                    logger.exception("jlcfootprint: storing %s %s failed", kind, uuid)
                    error = reason(problem)
            if error:
                self._give_up(waiting, error)
            self._tell(settled)

    def _store_document(self, kind: str, document: Any, waiting: list[str]) -> None:
        """Store what EasyEDA served, or that it has nothing usable, for the parts waiting on it."""
        record = document.record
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

    def _take_answer(self, lcsc: str, request: tuple[str, str]) -> bool:
        """Take one answer off what a part number waits for; say whether it is settled now."""
        requests = self.waiting[lcsc]
        requests.discard(request)
        missing = self.cache.needs(lcsc, self.now())
        if missing and requests:
            return False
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

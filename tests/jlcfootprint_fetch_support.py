"""Test doubles for the fetch path and for the code that runs on it; each says what it stands in for."""

from __future__ import annotations

import copy
from types import SimpleNamespace

from jlcfootprint.cache import Cache
from jlcfootprint.controller import FootprintCheck
from jlcfootprint.easyeda_client import FOOTPRINT, SYMBOL, Document, Lookup
from jlcfootprint.easyeda_parse import (
    ComponentRecord,
    DeviceHit,
    DevicesResult,
    FootprintRecord,
    SymbolRecord,
)
from jlcfootprint.geometry import Pad
from jlcfootprint.kicad_adapter import BoardPart
from jlcfootprint.verdicts import VerdictStore
from jlcfootprint.worker import Buckets

from .jlcfootprint_support import recorded


class Clock:
    """A clock that only advances when something waits on it."""

    def __init__(self):
        self.now = 1000.0
        self.waits = []

    def __call__(self):
        """Return the current fake time."""
        return self.now

    def wait(self, seconds):
        """Advance by the pause and report that nobody asked to stop."""
        self.waits.append(seconds)
        self.now += seconds
        return False


# Pads as KiCad 10's own library draws them.


def sot23(reference: str, lcsc: str = "C2132", is_bottom: bool = False) -> BoardPart:
    """Return a SOT-23 transistor; its JLC footprint is turned by 180 degrees."""
    pads = tuple(
        Pad(number, x, y, 1.475, 0.6, 0.0, function)
        for number, x, y, function in (
            ("1", -0.9375, -0.95, "B"),
            ("2", -0.9375, 0.95, "E"),
            ("3", 0.9375, 0.0, "C"),
        )
    )
    footprint = "Package_TO_SOT_SMD:SOT-23"
    return BoardPart(reference, lcsc, footprint, is_bottom, 0.0, pads, key=reference)


def two_pads(
    reference: str,
    lcsc: str,
    footprint: str,
    half: float,
    size: tuple[float, float],
    functions: str = "",
) -> BoardPart:
    """Return a part with two pads ``half`` a pitch either side of its centre."""
    first, second = functions or ("", "")
    pads = (
        Pad("1", -half, 0.0, *size, 0.0, first),
        Pad("2", half, 0.0, *size, 0.0, second),
    )
    return BoardPart(reference, lcsc, footprint, False, 0.0, pads, key=reference)


def led(reference: str, lcsc: str = "C2286") -> BoardPart:
    """Return an 0603 LED with K on pad 1; JLC numbers that part's pads the other way."""
    return two_pads(
        reference, lcsc, "LED_SMD:LED_0603_1608Metric", 0.7875, (0.875, 0.95), "KA"
    )


def sod323(reference: str, functions: str, lcsc: str = "C7502694") -> BoardPart:
    """Return a SOD-323 diode whose pads 1 and 2 have these functions, "KA" or "AK"."""
    return two_pads(
        reference, lcsc, "Diode_SMD:D_SOD-323", 1.05, (0.6, 0.45), functions
    )


def alias(lcsc: str, source: str = "C2132") -> ComponentRecord:
    """Return the recorded part under another LCSC (same footprint and symbol)."""
    record = copy.deepcopy(recorded(source))
    record.lcsc = lcsc
    return record


class FakeClient:
    """Answer the three Pro calls from recorded classic responses; count every call.

    A part's symbol uuid is ``sym-<lcsc>``; its footprint uuid is the classic
    record's, so two parts sharing a footprint share one document.
    """

    def __init__(self, records=None):
        self.records = records or {}
        self.lookups = []
        self.documents = []
        self.fail_lookups = False
        # Documents by uuid: those whose request fails, those EasyEDA serves in a
        # form the parser cannot read, and those it has nothing for.
        self.failing = set()
        self.unreadable = set()
        self.missing = set()

    def search_by_codes(self, codes):
        """Return hits for the recorded parts and misses for the rest."""
        codes = list(codes)
        self.lookups.append(codes)
        if self.fail_lookups:
            return Lookup(
                codes, DevicesResult(error="HTTP 403 after retries"), transient=True
            )
        devices = DevicesResult()
        for code in codes:
            record = self.records.get(code)
            if record is not None:
                devices.hits[code] = DeviceHit(
                    code, f"sym-{code}", record.puuid, record.package_name
                )
        devices.missing = [code for code in codes if code not in devices.hits]
        return Lookup(codes, devices)

    def _problem(self, kind, uuid, record_type):
        """Return the document a request with trouble gives, None for a good one."""
        self.documents.append((kind, uuid))
        if uuid in self.failing:
            failed = record_type(uuid, error="HTTP 500 after retries")
            return Document(kind, uuid, failed, transient=True)
        if uuid in self.unreadable:
            return Document(
                kind, uuid, record_type(uuid, error="not readable"), unreadable=True
            )
        if uuid in self.missing:
            return Document(kind, uuid, record_type(uuid, status="none"))
        return None

    def fetch_footprint(self, puuid):
        """Return the recorded footprint with this uuid."""
        if problem := self._problem(FOOTPRINT, puuid, FootprintRecord):
            return problem
        record = next(each for each in self.records.values() if each.puuid == puuid)
        return Document(
            FOOTPRINT,
            puuid,
            FootprintRecord(
                puuid=puuid,
                status="ok",
                package_name=record.package_name,
                pads=record.pads,
                skipped_pads=record.skipped_pads,
                footprint_shapes=record.footprint_shapes,
                footprint_origin=record.footprint_origin,
            ),
        )

    def fetch_symbol(self, uuid):
        """Return the recorded symbol pins for ``sym-<lcsc>``."""
        if problem := self._problem(SYMBOL, uuid, SymbolRecord):
            return problem
        record = self.records[uuid[len("sym-") :]]
        return Document(
            SYMBOL,
            uuid,
            SymbolRecord(
                uuid=uuid,
                status="ok",
                pins=record.symbol_pins,
                shapes=record.symbol_shapes,
            ),
        )


def recorded_client():
    """Return a client that knows the parts of ``sot23``, ``led`` and ``sod323``."""
    return FakeClient({lcsc: recorded(lcsc) for lcsc in ("C2132", "C2286", "C7502694")})


def unthreaded(check_class, cache, verdicts, on_change, *, client, clock):
    """Return a check on a fake clock whose ``start`` only sets ``started``."""
    check = check_class(
        cache,
        verdicts,
        on_change,
        client=client,
        buckets=Buckets.default(clock=clock, jitter=lambda: 0.0),
        now=clock,
    )
    check.worker.clock = clock
    check.worker.wait = clock.wait
    check.worker.lookup_added_at = clock()
    check.started = False
    check.worker.start = lambda: setattr(check, "started", True)
    return check


def footprint_check(folder, client=None):
    """Return a check over the cache and store in ``folder``, its client and what it reported.

    Nothing starts its thread: ``check.worker.run_pending()`` serves the queues on
    the caller's, on a clock that only waiting advances.
    """
    client = client or recorded_client()
    changes = []
    clock = Clock()
    check = unthreaded(
        FootprintCheck,
        Cache(str(folder / "cache.db")),
        VerdictStore(str(folder / "project.db")),
        changes.append,
        client=client,
        clock=clock,
    )
    return SimpleNamespace(check=check, client=client, changes=changes, clock=clock)
